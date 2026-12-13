#!/bin/bash
# gateway-mem-watchdog (no_agent cron)
# Clean-restart the Hermes gateway if it leaks past a threshold, BEFORE the
# host OOM killer fires (hard SIGKILL + host swap thrashing). The gateway is
# s6-supervised, so a SIGTERM triggers a clean supervised restart (workers/Pi
# survive; only the leaking gateway process is recycled).
#
# Diagnosis (2026-10-03): the gateway process grew to 40-50GB RSS over ~1h of
# heavy use and was OOM-killed by the host 4 times (cgroup oom_kill=4), cutting
# in-flight streams. This is a memory leak in the gateway, separate from the
# llama-scheduler model wedge. The real fix is finding the leak; this watchdog
# is the safety net that converts a hard host OOM into a clean early restart.
#
# Silent when healthy (no stdout) — watchdog pattern. Prints only when it acts.
set -u
THRESHOLD_GB="${GATEWAY_MEM_THRESHOLD_GB:-25}"
LOG="${AI_STACK_DIR:-$(dirname "$(readlink -f "$0")")/..}/logs/gateway-mem-watchdog.log"
mkdir -p "$(dirname "$LOG")"

# The gateway is: /opt/hermes/.venv/bin/python3 .../hermes gateway run --replace
PID="$(pgrep -f 'hermes gateway run' | head -1 || true)"
if [ -z "$PID" ]; then
  exit 0   # no gateway running; nothing to do
fi

RSS_KB="$(awk '/^VmRSS:/{print $2}' "/proc/$PID/status" 2>/dev/null || true)"
if [ -z "$RSS_KB" ]; then
  echo "gateway-mem-watchdog: cannot read RSS for pid $PID"
  exit 0
fi
RSS_GB=$(( RSS_KB / 1024 / 1024 ))

if [ "$RSS_GB" -ge "$THRESHOLD_GB" ]; then
  TS="$(date -u +%FT%TZ)"
  echo "$TS gateway pid $PID RSS ${RSS_GB}GB >= ${THRESHOLD_GB}GB -> clean restart (SIGTERM, s6 restarts)" | tee -a "$LOG"
  kill -TERM "$PID" 2>/dev/null || true
  echo "$TS SIGTERM sent to gateway pid $PID" | tee -a "$LOG"
else
  exit 0   # healthy: silent
fi
