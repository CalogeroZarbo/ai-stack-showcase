#!/usr/bin/env python3
"""metrics-collector: 10s hardware sampling into SQLite (H-01).

Samples GPU (NVML, all visible devices), CPU, RAM, swap, disk IO and
filesystem usage from inside the container. /proc and /sys/block are NOT
namespaced by Docker, so readings are host-wide (verified on this stack).

One table, long format: raw_10s(ts, series, value). Downsampling and
pruning run in this same process. Tiers are RETENTION-BASED, not
consume-based: raw rows stay 7 days even after being rolled to 1min;
1min rows stay 90 days even after promotion to 1h. Aggregation of a
closed bucket is an idempotent recomputation (INSERT OR REPLACE), so no
double counting and a missed pass heals on the next one. Hourly
gpu_deep via nvidia-smi -q -d ROW_REMAPPER,PERFORMANCE for H-04.

Read-only by design: never restarts, stops or alters any service.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Optional

AI_STACK_DIR = os.environ.get(
    "AI_STACK_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    # Package 'nvidia-ml-py'; the legacy 'pynvml' name is deprecated.
    import pynvml  # type: ignore[import-untyped]
except ImportError:  # GPU sampling degrades to None values, rest survives.
    pynvml = None  # type: ignore[assignment]

LOG = logging.getLogger('metrics-collector')

# --- Configuration (all overridable by env) --------------------------------

INTERVAL_S = float(os.environ.get('METRICS_INTERVAL_S', '10'))
DB_PATH = os.environ.get(
    'METRICS_DB', AI_STACK_DIR + '/data/metrics.sqlite'
)
NICE_VALUE = int(os.environ.get('METRICS_NICE', '10'))
IONICE_CLASS = int(os.environ.get('METRICS_IONICE_CLASS', '3'))
BUSY_TIMEOUT_MS = int(os.environ.get('METRICS_BUSY_TIMEOUT_MS', '5000'))

DISK_DEVICE_PREFIXES = ('sd', 'nvme', 'hd', 'mmcblk', 'md', 'vd')
DISK_EXCLUDE_PREFIXES = ('loop', 'ram', 'zram', 'dm-', 'sr')
DISK_MIN_SIZE_SECTORS = 1024 * 1024  # skip tiny/ghost devices

# Retention for the three tiers, in days.
RAW_RETENTION_DAYS = float(os.environ.get('METRICS_RETAIN_RAW_DAYS', '7'))
MIN1_RETENTION_DAYS = float(os.environ.get('METRICS_RETAIN_1MIN_DAYS', '90'))
HOUR_RETENTION_DAYS = float(os.environ.get('METRICS_RETAIN_1H_DAYS', '365'))
DEEP_RETENTION_DAYS = float(os.environ.get('METRICS_RETAIN_DEEP_DAYS', '730'))

DEEP_INTERVAL_S = 3600.0  # hourly nvidia-smi deep query
DF_EVERY_N_SAMPLES = 6  # df is a capacity gauge; per-minute is plenty

# Catch-up windows for the rollup scans: a pass only re-aggregates buckets
# closed within the window (the open bucket is never touched), so steady
# cost is bounded no matter how much history each tier keeps. Defaults
# cover the full retention span of the source tier: restart/catch-up
# after a downtime never loses an aggregation (rows beyond retention are
# gone from the source anyway).
RAW_SCAN_LOOKBACK_S = float(os.environ.get('METRICS_RAW_SCAN_LOOKBACK_S', 30 * 86400))
MIN1_SCAN_LOOKBACK_S = float(os.environ.get('METRICS_MIN1_SCAN_LOOKBACK_S', 120 * 86400))


def _utcnow_iso() -> str:
    """Current UTC time as ISO-8601 with seconds precision."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# --- Schema ----------------------------------------------------------------


def init_db(conn: sqlite3.Connection) -> None:
    """Create tables/indexes and the incremental-vacuum settings.

    Idempotent; also migrates a legacy hot-path index away.
    """
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        PRAGMA auto_vacuum=INCREMENTAL;
        PRAGMA wal_autocheckpoint=2000;
        CREATE TABLE IF NOT EXISTS raw_10s (
            ts TEXT NOT NULL,
            series TEXT NOT NULL,
            value REAL
        );
        DROP INDEX IF EXISTS idx_raw_ts_series;
        CREATE TABLE IF NOT EXISTS rollup_1min (
            bucket INTEGER NOT NULL,
            series TEXT NOT NULL,
            avg REAL,
            max REAL,
            min REAL,
            samples INTEGER NOT NULL,
            PRIMARY KEY (bucket, series)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS rollup_1h (
            bucket INTEGER NOT NULL,
            series TEXT NOT NULL,
            avg REAL,
            max REAL,
            min REAL,
            samples INTEGER NOT NULL,
            PRIMARY KEY (bucket, series)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS gpu_deep (
            ts TEXT NOT NULL,
            gpu_index INTEGER NOT NULL,
            metric TEXT NOT NULL,
            value TEXT,
            PRIMARY KEY (ts, gpu_index, metric)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS rollup_state (
            dst TEXT PRIMARY KEY,
            last_bucket INTEGER NOT NULL
        ) WITHOUT ROWID;
        """
    )


# --- Promotion watermarks ------------------------------------------------------


def _get_last_bucket(conn: sqlite3.Connection, dst: str) -> Optional[int]:
    """Last bucket already aggregated into dst (None = never ran)."""
    row = conn.execute(
        'SELECT last_bucket FROM rollup_state WHERE dst = ?', (dst,)
    ).fetchone()
    return int(row[0]) if row else None


def _set_last_bucket(conn: sqlite3.Connection, dst: str, bucket: int) -> None:
    """Advance the watermark (call inside the aggregation txn)."""
    conn.execute(
        'INSERT INTO rollup_state (dst, last_bucket) VALUES (?, ?)'
        ' ON CONFLICT(dst) DO UPDATE SET'
        ' last_bucket = MAX(excluded.last_bucket, rollup_state.last_bucket)',
        (dst, bucket),
    )


# --- Process priority -------------------------------------------------------


def set_process_priority() -> None:
    """nice +N and ionice class 3 (idle): we only win IO when the disk is free.

    class 3 IS the idle class in ionice's numbering; it takes no priority
    level (passing -n 7 prints a warning and is ignored — do not add it).
    """
    try:
        os.nice(NICE_VALUE)
    except OSError as exc:
        LOG.warning('nice(%d) failed: %s', NICE_VALUE, exc)
    try:
        ionice = shutil.which('ionice')
        if ionice:
            subprocess.run(
                [ionice, '-c', str(IONICE_CLASS), '-p', str(os.getpid())],
                check=False,
                timeout=10,
            )
    except OSError as exc:
        LOG.warning('ionice failed: %s', exc)


# --- DB helpers --------------------------------------------------------------


def _epoch_expr(col: str) -> str:
    """SQL expression converting our ISO-8601 UTC ts column to unix epoch.

    strftime('%s') is INTEGER — never julianday float math here: the
    fractional day * 86400 jitters by ~µs and silently splits a minute
    across two buckets.
    """
    return f"CAST(strftime('%s', {col}) AS INTEGER)"


def insert_samples(
    conn: sqlite3.Connection, ts: str, samples: dict[str, Optional[float]]
) -> None:
    """Insert one sample batch into raw_10s (parametric, single txn)."""
    rows = [(ts, name, value) for name, value in samples.items()]
    conn.executemany('INSERT INTO raw_10s (ts, series, value) VALUES (?, ?, ?)', rows)


# --- CPU / RAM / swap ---------------------------------------------------------


def read_proc_stat() -> tuple[int, int]:
    """Total and idle jiffies from /proc/stat (host-wide: no /proc ns)."""
    with open('/proc/stat') as fh:
        fields = [int(x) for x in fh.readline().split()[1:]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    return sum(fields), idle


def cpu_percent(prev: tuple[int, int], cur: tuple[int, int]) -> Optional[float]:
    """CPU busy %% between two /proc/stat snapshots (delta-based)."""
    d_total = cur[0] - prev[0]
    d_idle = cur[1] - prev[1]
    if d_total <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (d_total - d_idle) / d_total))


def read_meminfo() -> dict[str, float]:
    """RAM/swap gauges from /proc/meminfo in kB (host-wide)."""
    want = {
        'MemTotal': 'mem.total_kb',
        'MemFree': 'mem.free_kb',
        'MemAvailable': 'mem.available_kb',
        'Buffers': 'mem.buffers_kb',
        'Cached': 'mem.cached_kb',
        'SwapTotal': 'swap.total_kb',
        'SwapFree': 'swap.free_kb',
    }
    out: dict[str, float] = {}
    with open('/proc/meminfo') as fh:
        for line in fh:
            key = line.split(':', 1)[0]
            name = want.get(key)
            if name:
                out[name] = float(line.split()[-2])
    if 'mem.total_kb' in out and 'mem.available_kb' in out:
        out['mem.used_kb'] = out['mem.total_kb'] - out['mem.available_kb']
    if 'swap.total_kb' in out and 'swap.free_kb' in out:
        out['swap.used_kb'] = out['swap.total_kb'] - out['swap.free_kb']
    return out


# --- Disk --------------------------------------------------------------------


def read_diskstats() -> dict[str, tuple[int, int, int, int, int]]:
    """Whole-block-device counters: name -> (rd_ios, rd_sect, wr_ios, wr_sect, io_ms).

    Only physical whole disks (nvme0n1, sda...); partitions, loop and dm
    devices are excluded to keep the series set small and meaningful.
    """
    out: dict[str, tuple[int, int, int, int, int]] = {}
    with open('/proc/diskstats') as fh:
        for line in fh:
            parts = line.split()
            if len(parts) < 18:
                continue
            name = parts[2]
            if name.startswith(DISK_EXCLUDE_PREFIXES):
                continue
            if name.startswith('nvme'):
                if 'p' in name[6:]:
                    continue  # nvme0n1p1 -> keep whole disks only
            elif name.startswith('mmcblk'):
                if 'p' in name[6:]:
                    continue
            elif not name.startswith(DISK_DEVICE_PREFIXES):
                continue
            elif any(ch.isdigit() for ch in name[2:]):
                continue  # sda1 etc.
            if int(parts[5]) < DISK_MIN_SIZE_SECTORS and int(parts[9]) == 0:
                continue
            out[name] = (
                int(parts[3]),
                int(parts[5]),
                int(parts[7]),
                int(parts[9]),
                int(parts[12]),
            )
    return out


def disk_rates(
    prev: dict[str, tuple[int, int, int, int, int]],
    cur: dict[str, tuple[int, int, int, int, int]],
    dt: float,
) -> dict[str, float]:
    """Per-device IOPS / MB-per-s / busy%% from counter deltas.

    dt is the sampling interval in SECONDS. /proc io_ms is already
    milliseconds: busy_pct = 100 * io_ms_delta / (dt * 1000). A saturated
    disk over a 10 s tick must read 100.0, not 0.1 (Regina review #1
    FINDING 2 — a caller that pre-converted dt to ms reintroduces the
    1000x understatement; do not "fix" this by passing ms).
    Negative deltas (device disappeared, reboot, counter reset) are dropped.
    """
    out: dict[str, float] = {}
    if dt <= 0:
        return out
    for name, counters in cur.items():
        if name not in prev:
            continue
        deltas = [c - p for c, p in zip(counters, prev[name])]
        if any(d < 0 for d in deltas):
            continue
        rd_ios, rd_sect, wr_ios, wr_sect, io_ms = deltas
        prefix = f'disk.{name}'
        out[f'{prefix}.read_iops'] = rd_ios / dt
        out[f'{prefix}.write_iops'] = wr_ios / dt
        out[f'{prefix}.read_mbs'] = rd_sect * 512.0 / dt / 1e6
        out[f'{prefix}.write_mbs'] = wr_sect * 512.0 / dt / 1e6
        out[f'{prefix}.busy_pct'] = max(
            0.0, min(100.0, 100.0 * io_ms / (dt * 1000.0))
        )
    return out


def read_df(mounts: list[str]) -> dict[str, float]:
    """Filesystem capacity gauges (used/total bytes) for configured mounts."""
    out: dict[str, float] = {}
    for mount in mounts:
        try:
            usage = shutil.disk_usage(mount)
        except OSError:
            continue
        label = mount.strip('/').replace('/', '_') or 'root'
        out[f'df.{label}.used_bytes'] = float(usage.used)
        out[f'df.{label}.total_bytes'] = float(usage.total)
    return out


# --- GPU ---------------------------------------------------------------------


class GpuSampler:
    """NVML sampler for all visible GPUs (runtime nvidia exposes both)."""

    def __init__(self) -> None:
        self._handles: list[object] = []
        self._names: dict[int, str] = {}
        self._available = False
        if pynvml is None:
            LOG.warning('pynvml/nvidia-ml-py not importable; GPU series disabled')
            return
        try:
            pynvml.nvmlInit()
            count = pynvml.nvmlDeviceGetCount()
            for idx in range(count):
                self._handles.append(pynvml.nvmlDeviceGetHandleByIndex(idx))
                self._names[idx] = self._device_name(idx)
            self._available = True
            LOG.info('NVML ready: %d GPU(s) %s', count, self._names)
        except Exception as exc:  # nvml raises its own exception type
            LOG.warning('NVML init failed; GPU series disabled: %s', exc)
            self._handles = []

    def deep_available(self) -> bool:
        """True when GPU sampling works (deep queries share the same gate)."""
        return self._available

    @staticmethod
    def _decode(value: object) -> str:
        return (
            value.decode(errors='replace') if isinstance(value, bytes) else str(value)
        )

    def _device_name(self, idx: int) -> str:
        try:
            return self._decode(pynvml.nvmlDeviceGetName(self._handles[idx]))
        except Exception:
            return f'gpu{idx}'

    def sample(self) -> dict[str, Optional[float]]:
        """Per-GPU gauges keyed gpuN.util etc (N = NVML index, stable PCI order)."""
        if not self._available:
            return {}
        out: dict[str, Optional[float]] = {}
        for idx, handle in enumerate(self._handles):
            prefix = f'gpu{idx}'
            out[f'{prefix}.name_id'] = float(idx)  # keeps series presence stable
            try:
                out[f'{prefix}.util'] = float(
                    pynvml.nvmlDeviceGetUtilizationRates(handle).gpu
                )
            except Exception:
                out[f'{prefix}.util'] = None
            try:
                mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
                out[f'{prefix}.mem_used_mb'] = mem.used / 1e6
                out[f'{prefix}.mem_free_mb'] = mem.free / 1e6
                out[f'{prefix}.mem_total_mb'] = mem.total / 1e6
            except Exception:
                for key in ('mem_used_mb', 'mem_free_mb', 'mem_total_mb'):
                    out[f'{prefix}.{key}'] = None
            for attr, key, scale in (
                ('nvmlDeviceGetTemperature', 'temp_c', 1.0),
                ('nvmlDeviceGetPowerUsage', 'power_w', 1e-3),
                ('nvmlDeviceGetFanSpeed', 'fan_pct', 1.0),
            ):
                try:
                    fn = getattr(pynvml, attr)
                    if attr.endswith('Temperature'):
                        out[f'{prefix}.{key}'] = scale * float(
                            fn(handle, pynvml.NVML_TEMPERATURE_GPU)
                        )
                    else:
                        out[f'{prefix}.{key}'] = scale * float(fn(handle))
                except Exception:
                    out[f'{prefix}.{key}'] = None
        return out

    def deep_sample(self) -> list[tuple[int, str, Optional[str]]]:
        """(gpu_index, metric, text) rows from nvidia-smi -q deep query."""
        nvidia_smi = shutil.which('nvidia-smi')
        if not nvidia_smi:
            return []
        # NB: THROTTLE_REASON is not a valid -d keyword on driver 580;
        # PERFORMANCE carries the Clocks Event Reasons (throttle) block.
        try:
            proc = subprocess.run(
                [nvidia_smi, '-q', '-d', 'ROW_REMAPPER,PERFORMANCE'],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            LOG.warning('nvidia-smi deep query failed: %s', exc)
            return []
        if proc.returncode != 0:
            LOG.warning('nvidia-smi deep query rc=%d', proc.returncode)
            return []
        rows: list[tuple[int, str, Optional[str]]] = []
        # nvidia-smi -q lists GPUs in NVML index order; count the section
        # headers instead of parsing the PCI id out of them.
        current_gpu: Optional[int] = -1
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith('GPU '):
                current_gpu += 1
                continue
            if current_gpu is None or ':' not in stripped:
                continue
            metric, _, value = stripped.partition(':')
            metric = metric.strip().replace(' ', '_')
            value = value.strip()
            # ROW_REMAPPER lines match on the metric name; throttle (Clocks
            # Event Reasons) lines are recognised by their Active/Not Active
            # value — the reason name itself (e.g. "Idle") is not a keyword.
            name_match = any(
                token in metric for token in ('Remap', 'Correctable', 'Throttle')
            )
            value_match = value in ('Active', 'Not Active')
            if name_match or value_match:
                rows.append((current_gpu, metric, value or None))
        return rows


# --- Downsampling / pruning ----------------------------------------------------


def _rollup(conn: sqlite3.Connection, dst: str, bucket_s: int, lookback_s: float) -> int:
    """Re-aggregate raw rows of the catch-up window into dst buckets.

    No DELETE here: raw rows are kept until prune() applies
    RAW_RETENTION_DAYS (this is what makes the advertised raw-7d tier
    real — Regina review #1 FINDING 1). Aggregating a closed bucket twice
    is a no-op (INSERT OR REPLACE recomputes the same numbers), so a
    missed pass simply heals on the next downsample. The open bucket is
    never touched. The lookback window bounds the scan cost against the
    full retained raw tier.
    """
    jd = _epoch_expr('ts')
    now_bucket = int(time.time()) // bucket_s
    with conn:
        cur = conn.execute(
            f"""
            INSERT OR REPLACE INTO {dst} (bucket, series, avg, max, min, samples)
            SELECT {jd} / {bucket_s} AS bucket,
                   series, AVG(value), MAX(value), MIN(value), COUNT(value)
            FROM raw_10s
            WHERE value IS NOT NULL
              AND {jd} < {now_bucket} * {bucket_s}
              AND {jd} >= ({now_bucket} * {bucket_s}) - {lookback_s}
            GROUP BY bucket, series
            """,
        )
        written = cur.rowcount
    LOG.debug('rollup raw->%s: %d rows written', dst, written)
    return written


def downsample(conn: sqlite3.Connection) -> None:
    """raw -> 1min, 1min -> 1h, then prune per-tier retention + vacuum.

    Both rollups are idempotent recomputations over a closed-bucket
    catch-up window; nothing is deleted except by prune() retention.
    """
    rolled = _rollup(conn, 'rollup_1min', 60, RAW_SCAN_LOOKBACK_S)
    if rolled:
        LOG.debug('rolled up %d 1min points', rolled)
    epoch = int(time.time())
    hour_bucket = epoch // 3600
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO rollup_1h (bucket, series, avg, max, min, samples)
            SELECT bucket / 60, series,
                   SUM(avg * samples) / SUM(samples), MAX(max), MIN(min), SUM(samples)
            FROM rollup_1min
            -- rollup_1min buckets are MINUTES since epoch; rollup_1h
            -- buckets are HOURS since epoch. Closed hours only:
            -- minute-bucket < hour_bucket * 60, bounded by the
            -- catch-up window.
            WHERE bucket < ? AND samples > 0
              AND bucket >= ?
            GROUP BY series, bucket / 60
            """,
            (hour_bucket * 60, hour_bucket * 60 - MIN1_SCAN_LOOKBACK_S // 60),
        )
    prune(conn)


def prune(conn: sqlite3.Connection) -> None:
    """Drop tiers past retention and shrink the file incrementally.

    NB: rollup buckets are in their own units (minutes / hours since
    epoch) — the epoch threshold MUST be divided by the bucket size
    before comparing. A raw-epoch threshold here is 60x/3600x too high
    and silently deletes the entire tier. Text tiers (raw_10s, gpu_deep)
    filter with _epoch_expr, NOT julianday(): julianday() returns days
    since 4713 BC, so comparing it to time.time()/86400 (days since
    1970) is always false and NOTHING is ever pruned.
    """
    epoch_s = int(time.time())
    with conn:
        conn.execute(
            f'DELETE FROM raw_10s WHERE {_epoch_expr("ts")} < ?',
            (epoch_s - int(RAW_RETENTION_DAYS * 86400),),
        )
        conn.execute(
            'DELETE FROM rollup_1min WHERE bucket < ?',
            ((epoch_s - int(MIN1_RETENTION_DAYS * 86400)) // 60,),
        )
        conn.execute(
            'DELETE FROM rollup_1h WHERE bucket < ?',
            ((epoch_s - int(HOUR_RETENTION_DAYS * 86400)) // 3600,),
        )
        conn.execute(
            f'DELETE FROM gpu_deep WHERE {_epoch_expr("ts")} < ?',
            (epoch_s - int(DEEP_RETENTION_DAYS * 86400),),
        )
    conn.execute('PRAGMA incremental_vacuum')


def ensure_ts_index(conn: sqlite3.Connection) -> None:
    """Add the epoch-expression indexes once raw data is large enough.

    The expression must match _epoch_expr() EXACTLY
    (CAST(strftime('%s', ts) AS INTEGER)) or SQLite ignores the index
    and every prune/rollup does a full scan of the retained raw tier.
    A plain ts index is useless for these predicates.
    """
    n = conn.execute('SELECT COUNT(*) FROM raw_10s').fetchone()[0]
    if n > 50_000:
        with conn:
            conn.execute(
                'CREATE INDEX IF NOT EXISTS idx_raw_epoch ON raw_10s'
                " (CAST(strftime('%s', ts) AS INTEGER))"
            )


# --- Main loop -----------------------------------------------------------------


def run_forever(db_path: str, interval: float, max_ticks: int = 0) -> None:
    """Sample loop: every tick one batch to raw_10s; hourly deep + rollups."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
    init_db(conn)
    set_process_priority()

    gpu = GpuSampler()
    # df is OFF by default: sampling a host mount needs a read-only bind of
    # it, and the data disk lives outside the home dir (agent mount policy)
    # -> requires explicit operator approval. Without a bind, shutil.disk_usage
    # would silently report the container overlay rootfs instead of the
    # real filesystem (Regina review #1 FINDING 3). Set METRICS_DF_MOUNTS
    # only together with matching read-only bind mounts in compose.
    mounts = [
        m.strip()
        for m in os.environ.get('METRICS_DF_MOUNTS', '').split(',')
        if m.strip()
    ]
    prev_stat: Optional[tuple[int, int]] = None
    prev_disk: dict[str, tuple[int, int, int, int, int]] = {}
    tick = 0
    last_downsample = 0.0
    last_deep = DEEP_INTERVAL_S  # fire deep query immediately on first pass
    last_wall = time.monotonic()
    LOG.info(
        'metrics-collector starting: db=%s interval=%.0fs mounts=%s',
        db_path,
        interval,
        mounts,
    )
    while True:
        loop_start = time.monotonic()
        tick += 1
        now = _utcnow_iso()
        wall_dt = time.monotonic() - last_wall
        last_wall = time.monotonic()
        try:
            cur_stat = read_proc_stat()
            samples: dict[str, Optional[float]] = {}
            if prev_stat is not None:
                samples['cpu.pct'] = cpu_percent(prev_stat, cur_stat)
                samples['load.1m'] = float(os.getloadavg()[0])
            prev_stat = cur_stat
            samples.update(read_meminfo())
            cur_disk = read_diskstats()
            # disk_rates wants the interval in SECONDS; io_ms counters are
            # already milliseconds — multiplying again understates busy_pct
            # 1000x (Regina review #1 FINDING 2).
            samples.update(disk_rates(prev_disk, cur_disk, wall_dt))
            prev_disk = cur_disk
            samples.update(gpu.sample())
            if tick % DF_EVERY_N_SAMPLES == 0:
                samples.update(read_df(mounts))
            insert_samples(conn, now, samples)
        except sqlite3.Error as exc:
            LOG.error('DB write failed (continuing): %s', exc)
            try:
                conn.close()
            except sqlite3.Error:
                pass
            time.sleep(min(60.0, interval * 6))
            conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000.0)
            conn.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
            init_db(conn)
            continue
        except Exception as exc:  # never let one bad gauge kill sampling
            LOG.exception('sample failed (continuing): %s', exc)

        elapsed_deep = time.time() - last_downsample
        if elapsed_deep >= 60.0:
            try:
                downsample(conn)
                ensure_ts_index(conn)
                last_downsample = time.time()
            except sqlite3.Error as exc:
                LOG.error('downsample failed: %s', exc)
        if time.time() - last_deep >= DEEP_INTERVAL_S and gpu.deep_available():
            try:
                rows = gpu.deep_sample()
                if rows:
                    with conn:
                        conn.executemany(
                            'INSERT OR REPLACE INTO gpu_deep (ts, gpu_index, metric, value)'
                            ' VALUES (?, ?, ?, ?)',
                            [(now, idx, metric, value) for idx, metric, value in rows],
                        )
                last_deep = time.time()
            except (sqlite3.Error, Exception) as exc:
                LOG.error('deep sample failed: %s', exc)

        if max_ticks and tick >= max_ticks:
            with conn:  # flush the last open minute so rollups are testable
                pass
            downsample(conn)
            conn.close()
            return
        pause = max(0.0, interval - (time.monotonic() - loop_start))
        time.sleep(pause)


def main() -> None:
    """CLI entry."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=DB_PATH, help='SQLite database path')
    parser.add_argument('--interval', type=float, default=INTERVAL_S, help='seconds')
    parser.add_argument(
        '--ticks', type=int, default=0, help='stop after N samples (0 = forever)'
    )
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        stream=sys.stdout,
    )
    run_forever(args.db, args.interval, args.ticks)


if __name__ == '__main__':
    main()
