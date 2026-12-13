"""Pipeline checks for metrics_collector: bucketing, promotion, retention.

No GPU required: synthesises raw rows at synthetic timestamps and asserts
the bucket-unit/epoch pitfalls documented in README.md behave. Run with
pytest or plain python3 (in-repo, no container paths).

Retention model under test (Regina review #1, FINDING 1 fix): tiers are
RETENTION-BASED. rollup() never deletes source rows; raw keeps
RAW_RETENTION_DAYS and rollup_1min keeps MIN1_RETENTION_DAYS after being
aggregated upward. Aggregation is an idempotent recomputation, so running
downsample() twice must not double count.
"""

import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metrics_collector as mc

DB = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'test_pipeline.sqlite'
)


def test_pipeline() -> None:
    """All checks in one flow: order matters (tiers build on each other)."""
    for suf in ('', '-wal', '-shm'):
        try:
            os.remove(DB + suf)
        except FileNotFoundError:
            pass

    conn = sqlite3.connect(DB)
    mc.init_db(conn)
    now = int(time.time())

    def raw_at(ts_epoch: float, series: str, value: float) -> None:
        ts = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts_epoch))
        conn.execute('INSERT INTO raw_10s VALUES (?,?,?)', (ts, series, value))

    # Fresh closed MINUTE placed mid-hour: an hour-closed test at the top of
    # an hour used to be flaky (the fresh minute fell into a just-closed
    # hour and got promoted+deleted). Retention-based promotion must keep
    # it in the 1min tier at ANY wall-clock offset within the hour.
    minute = (now // 60) * 60 - 120
    old = (now // 60) * 60 - 10 * 86400  # closed minute, 10 days old
    for k in range(60):
        raw_at(minute + k, 'cpu.pct', 40.0)
    for k in range(60):
        raw_at(old + k, 'cpu.pct', 80.0)
    conn.commit()

    mc.downsample(conn)
    r1m = conn.execute('SELECT bucket, samples FROM rollup_1min ORDER BY bucket').fetchall()
    r1h = conn.execute('SELECT bucket, avg, samples FROM rollup_1h ORDER BY bucket').fetchall()
    # Lookback covers the 10d-old raw too: BOTH minutes aggregate into 1min.
    assert r1m == [(old // 60, 60), (minute // 60, 60)], f'both closed minutes in 1min tier: {r1m}'
    assert r1h == [(old // 3600, 80.0, 60)], f'old minute must promote to 1h tier: {r1h}'

    # --- FINDING 1: rollup consumes nothing; only prune() deletes ----------
    # prune() (RAW_RETENTION_DAYS=7d) has already dropped the 10d-old raw;
    # the fresh minute's raw must still be there untouched by the rollup.
    raw_left = conn.execute('SELECT COUNT(*) FROM raw_10s').fetchone()[0]
    assert raw_left == 60, f'fresh raw must be kept until retention, got {raw_left}'
    old_raw = conn.execute(
        'SELECT COUNT(*) FROM raw_10s WHERE CAST(strftime(?, ts) AS INTEGER) < ?',
        ('%s', old + 60),
    ).fetchone()[0]
    assert old_raw == 0, 'beyond-retention raw must be pruned'

    # --- idempotence: re-running downsample must not double count ----------
    mc.downsample(conn)
    r1m2 = conn.execute('SELECT bucket, samples FROM rollup_1min ORDER BY bucket').fetchall()
    r1h2 = conn.execute('SELECT bucket, samples FROM rollup_1h ORDER BY bucket').fetchall()
    assert r1m2 == r1m, f'1min must be idempotent: {r1m} -> {r1m2}'
    assert r1h2 == [(b, s) for b, _, s in r1h], f'1h must be idempotent: {r1h} -> {r1h2}'

    # --- retention prunes each tier independently --------------------------
    mc.MIN1_RETENTION_DAYS = 2  # fresh bucket is 2 min old -> keep
    mc.HOUR_RETENTION_DAYS = 9  # hourly bucket is 10 days old -> drop
    mc.downsample(conn)
    assert conn.execute('SELECT bucket FROM rollup_1min').fetchall() == [(minute // 60,)]
    assert conn.execute('SELECT COUNT(*) FROM rollup_1h').fetchone()[0] == 0

    # --- 1h aggregation correctness: two full old hours ---------------------
    hour = now // 3600
    for h in (hour - 3, hour - 2):
        for m in range(h * 60, h * 60 + 60):
            conn.execute(
                'INSERT OR REPLACE INTO rollup_1min VALUES (?,?,?,?,?,?)',
                (m, 'cpu.pct', 50.0, 60.0, 40.0, 6),
            )
    conn.commit()
    mc.downsample(conn)
    r1h = sorted(conn.execute('SELECT bucket, avg, samples FROM rollup_1h').fetchall())
    assert [b for b, _, _ in r1h] == [hour - 3, hour - 2], r1h
    assert all(s == 360 and a == 50.0 for _, a, s in r1h), r1h

    # --- FINDING 1: a CLOSED hour stays in rollup_1min (not eager-deleted) --
    # Simulate running at the top of an hour: current hour has no minute
    # rows, the closed hour before it must remain in the 1min tier.
    mc.MIN1_RETENTION_DAYS = 90
    prev_closed_hour = (now // 3600) * 60 - 60
    for m in range(prev_closed_hour, prev_closed_hour + 60):
        conn.execute(
            'INSERT OR REPLACE INTO rollup_1min VALUES (?,?,?,?,?,?)',
            (m, 'load.1m', 1.0, 2.0, 0.0, 6),
        )
    conn.commit()
    mc.downsample(conn)
    stay = conn.execute(
        'SELECT COUNT(*) FROM rollup_1min WHERE series = ? AND bucket >= ?',
        ('load.1m', prev_closed_hour),
    ).fetchone()[0]
    assert stay == 60, f'closed-hour 1min rows must survive promotion: {stay}'

    # --- FINDING 2: busy_pct units (100% busy over a 10s tick == 100.0) -----
    prev = {'nvme0n1': (1000, 1000, 1000, 1000, 10000)}
    cur = {'nvme0n1': (1010, 1020, 1010, 1020, 20000)}  # +10000 io_ms in 10 s
    rates = mc.disk_rates(prev, cur, 10.0)
    assert rates['disk.nvme0n1.busy_pct'] == 100.0, rates
    rates_half = mc.disk_rates(prev, dict(
        nvme0n1=(1005, 1000, 1000, 1000, 15000),
    ), 10.0)
    assert rates_half['disk.nvme0n1.busy_pct'] == 50.0, rates_half
    assert rates['disk.nvme0n1.read_iops'] == 1.0, rates
    assert abs(rates['disk.nvme0n1.read_mbs'] - 20 * 512 / 10 / 1e6) < 1e-9, rates

    # --- deep + raw text-tier retention (epoch expr, not julianday) ----------
    day_ago = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - 86400))
    conn.execute('INSERT INTO gpu_deep VALUES (?,?,?,?)', (day_ago, 0, 'Idle', 'Not Active'))
    # old row inside the open (never rolled) bucket: only prune() can remove it
    conn.execute('INSERT INTO raw_10s VALUES (?,?,?)', (day_ago, 'cpu.pct', 1.0))
    mc.prune(conn)
    assert conn.execute('SELECT COUNT(*) FROM gpu_deep').fetchone()[0] == 1
    assert conn.execute('SELECT COUNT(*) FROM raw_10s').fetchone()[0] > 1
    mc.DEEP_RETENTION_DAYS = 0.5
    mc.RAW_RETENTION_DAYS = 0.5
    mc.prune(conn)
    assert conn.execute('SELECT COUNT(*) FROM gpu_deep').fetchone()[0] == 0
    # Only the day-old row is beyond 0.5d. The fresh minute's raw (60 rows)
    # survives — under the retention model raw is NEVER consumed by the
    # rollup (old pre-fix behaviour deleted it after one minute).
    assert conn.execute('SELECT COUNT(*) FROM raw_10s').fetchone()[0] == 60

    # --- retention index must be an expression index usable by the queries --
    # With 7d of raw retained, prune/rollup WITHOUT the index scan the whole
    # tier every minute. The index expression must match _epoch_expr().
    with conn:
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_raw_epoch ON raw_10s'
            " (CAST(strftime('%s', ts) AS INTEGER))"
        )
        conn.execute('ANALYZE')
    plan = ' '.join(
        r[3] for r in conn.execute(
            f"EXPLAIN QUERY PLAN DELETE FROM raw_10s WHERE {mc._epoch_expr('ts')} < ?",
            (now,),
        ).fetchall()
    )
    assert 'idx_raw_epoch' in plan, f'prune not using expression index: {plan}'

    conn.close()


def test_top_of_hour_deterministic() -> None:
    """Regina FINDING 4 regression: fresh minute must NEVER be promoted
    while its hour is open, whatever the wall clock says. Simulated by
    freezing mc.time() at the first second of an hour."""

    class FakeTime:
        """time() frozen; monotonic passthrough (unused by downsample)."""

        def __init__(self, frozen: float) -> None:
            self.frozen = frozen

        def time(self) -> float:
            return self.frozen

        def monotonic(self) -> float:
            return time.monotonic()

    real_time = mc.time
    # Frozen clock 2 minutes into an hour: the first minute of the hour is
    # CLOSED, the hour is OPEN — the exact window where Regina's flaky
    # test saw the fresh minute promoted and deleted.
    hour_start = (int(time.time()) // 3600) * 3600
    frozen = hour_start + 121  # fresh minute closed (ends at +60)
    fresh_minute = hour_start  # first minute of the OPEN hour, aligned
    conn = sqlite3.connect(':memory:')
    mc.init_db(conn)
    try:
        mc.time = FakeTime(frozen)  # type: ignore[assignment]
        for k in range(60):
            conn.execute(
                'INSERT INTO raw_10s VALUES (?,?,?)',
                (
                    time.strftime(
                        '%Y-%m-%dT%H:%M:%SZ', time.gmtime(fresh_minute + k)
                    ),
                    'cpu.pct',
                    10.0 + (k % 60),
                ),
            )
        conn.commit()
        mc.downsample(conn)
        r1m = conn.execute('SELECT bucket, samples FROM rollup_1min').fetchall()
        r1h = conn.execute('SELECT COUNT(*) FROM rollup_1h').fetchone()[0]
        assert r1m == [(fresh_minute // 60, 60)], r1m
        assert r1h == 0, 'open hour must NOT be promoted at top-of-hour'
        # the minute is promoted only once the hour is closed
        mc.time = FakeTime(frozen + 3600)  # type: ignore[assignment]
        mc.downsample(conn)
        assert conn.execute('SELECT COUNT(*) FROM rollup_1h').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM rollup_1min').fetchone()[0] == 1
    finally:
        mc.time = real_time  # type: ignore[assignment]
        conn.close()


if __name__ == '__main__':
    test_pipeline()
    test_top_of_hour_deterministic()
    print('ALL PIPELINE TESTS PASS')
