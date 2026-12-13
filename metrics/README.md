# metrics-collector — H-01 hardware sampling service

10-second sampler for GPU (NVML: 5090 + 5070 Ti), CPU, RAM, swap, disk IO
and filesystem capacity, writing to `ai-stack/data/metrics.sqlite` — the
SQLite store of the Hardware & Usage initiative. SEPARATE from
`usage.sqlite` by design (H1 plan decision: zero contention with the
llama-scheduler dual-writer; the U-01 schema work covers usage only).

## Layout

| File | Role |
|---|---|
| `metrics_collector.py` | sampler + downsampler + pruner (single process) |
| `Dockerfile` | python:3.13-slim + nvidia-ml-py + ionice (util-linux) |
| `requirements.txt` | pinned deps |
| `test_pipeline.py` | bucket/rollup/retention unit checks (no GPU needed) |

## Data model (single DB, long format)

Retention model (fixed in review #1): tiers are RETENTION-BASED. A rollup
NEVER consumes its source rows — every closed bucket is an idempotent
recomputation (INSERT OR REPLACE), so re-running after a restart heals a
missed aggregation and the advertised retentions are what you actually
get:

- `raw_10s(ts, series, value)` — one row per gauge per 10s tick; kept
  `METRICS_RETAIN_RAW_DAYS=7` days (prune only).
- `rollup_1min(bucket, series, avg, max, min, samples)` — bucket = minutes
  since epoch; kept 90 days (stays after promotion to 1h).
- `rollup_1h(...)` — bucket = hours since epoch; kept 365 days.
- `gpu_deep(ts, gpu_index, metric, value)` — hourly `nvidia-smi -q -d
  ROW_REMAPPER,PERFORMANCE` (driver 580: THROTTLE_REASON is not a valid
  -d keyword; PERFORMANCE carries the Clocks Event Reasons block). Kept
  730 days (wear trend for H-04).

Rollup scans are bounded by catch-up windows (`METRICS_RAW_SCAN_LOOKBACK_S`
default 30d, `METRICS_MIN1_SCAN_LOOKBACK_S` default 120d — each covers its
source tier's full retention span) so steady cost doesn't scale with the
whole retained tier. Once raw passes 50k rows, `ensure_ts_index()` creates
an EXPRESSION index on `CAST(strftime('%s', ts) AS INTEGER)` — a plain
`ts` index is invisible to the prune/rollup predicates.

Series: `cpu.pct`, `load.1m`, `mem.*_kb`, `swap.*_kb`,
`disk.<dev>.{read,write}_{iops,mbs}` + `busy_pct`, `gpu{N}.{util,
mem_used_mb,mem_free_mb,mem_total_mb,temp_c,power_w,fan_pct}`.
`df.<mnt>.*_bytes` are OFF by default: `METRICS_DF_MOUNTS` is unset
because sampling a host filesystem requires a read-only bind of it, and
the data disk lives outside the home directory (agent mount policy) → enabling
it needs explicit operator approval plus matching bind mounts. Without the bind the
code would silently report the container overlay rootfs as the fs.

## Ops notes (pitfalls found the hard way, 2026-11-05/06)

- **busy_pct units**: `disk_rates(dt)` takes the interval in SECONDS;
  /proc io_ms is already milliseconds — `100 * io_ms / (dt * 1000)`.
  Passing a pre-converted ms interval understates busy 1000x (review #1
  FINDING 2; covered by a unit check now).
- **Never `julianday()` against `time.time()/86400`**: julianday is days
  since 4713 BC; comparisons silently never match and pruning deletes
  nothing. `strftime('%s', ts)` is the integer epoch — used everywhere.
- **Bucket units**: rollup_1min buckets are minutes, rollup_1h hours;
  every epoch threshold must be divided by the bucket size before
  comparing (a raw-epoch threshold silently wipes a tier).
- `/proc/stat`, `/proc/meminfo`, `/proc/diskstats` in a container are
  host-wide (no /proc namespace) — VERIFIED on this stack (32 CPUs,
  96425816 kB MemTotal, nvme/sd devices visible inside hermes-agent-core).
  Do NOT bind-mount `/proc` — that would show PID-namespaced content.
- `ionice -c 3` is the idle class and takes no `-n` level (`-n 7` with
  `-c 3` prints a warning and is ignored). Process runs nice +10.
- WAL + busy_timeout 5000; DB dir must stay writable (WAL needs shm).

## Test

`python3 test_pipeline.py` (or pytest) inside the repo — no GPU required;
synthesises raw rows at synthetic timestamps and asserts bucketing,
hour-promotion, weighted aggregation, retention-based pruning (rollup
consumes nothing), idempotence of re-runs, busy_pct units, and — with a
frozen clock at the top of an hour — that an open hour is NEVER promoted
(the deterministic top-of-hour flake from review #1 FINDING 4).
