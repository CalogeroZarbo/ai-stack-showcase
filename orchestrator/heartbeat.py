#!/usr/bin/env python3
"""Orchestrator heartbeat — watchdog, zero LLM.

Periodic check of the persistent infrastructure. Prints a short alert ONLY
when something is wrong; when everything is fine stdout stays empty (silence).

Checks:
  1. llama-scheduler: health ok, expected model, llama_running, integrity
  2. agentmemory: health healthy
  3. neo4j: reachable over HTTP
  4. kanban: blocked cards (decisions needed) / ready cards not dispatched

Always exit 0 (the message is the alert). A non-zero exit means the script
itself crashed -> the cron runner sends an error alert.

Usage: no-agent cron job (stdout delivered verbatim, empty = silent).
"""
import json
import subprocess
import urllib.request
from datetime import datetime, timezone
import os

AI_STACK_DIR = os.environ.get(
    "AI_STACK_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

EXPECTED_MODELS = {"flash-next", "Qwen3.8-Flash-Next-Q4_K_XL-256k"}  # /health reports the canonical name; the role alias is accepted
TIMEOUT = 8
HERMES_BIN = "/opt/hermes/bin/hermes"
ALERT_LOG = AI_STACK_DIR + "/orchestrator/alerts.log"

problems = []


def _agentmemory_secret():
    """Read AGENTMEMORY_SECRET from env or ai-stack/.env (API needs Bearer)."""
    import os, re
    sec = os.environ.get("AGENTMEMORY_SECRET")
    if sec:
        return sec.strip()
    env_path = AI_STACK_DIR + "/.env"
    try:
        with open(env_path) as f:
            for line in f:
                m = re.match(r"^\s*AGENTMEMORY_SECRET\s*=\s*(\S+)\s*$", line)
                if m:
                    return m.group(1).strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def get_json(url):
    headers = {"Accept": "application/json"}
    if "agentmemory" in url:
        sec = _agentmemory_secret()
        if sec:
            headers["Authorization"] = f"Bearer {sec}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode())


# 1. llama-scheduler
try:
    h = get_json("http://llama-scheduler:8083/health")
    if h.get("status") != "ok":
        problems.append(f"llama-scheduler: status={h.get('status')}")
    cm = h.get("current_model")
    if cm and cm not in EXPECTED_MODELS:
        problems.append(
            f"llama-scheduler: unexpected model {cm} (expected {EXPECTED_MODELS})"
        )
    if not h.get("llama_running"):
        problems.append("llama-scheduler: llama-server not running")
    integ = h.get("model_integrity") or {}
    if integ.get("ok") is False:
        problems.append("llama-scheduler: model_integrity FAILED")
except Exception as e:
    problems.append(f"llama-scheduler: unreachable ({type(e).__name__})")

# 2. agentmemory
try:
    h = get_json("http://agentmemory:3111/agentmemory/health")
    if h.get("status") != "healthy":
        problems.append(f"agentmemory: status={h.get('status')}")
except Exception as e:
    problems.append(f"agentmemory: unreachable ({type(e).__name__})")

# 3. neo4j
try:
    with urllib.request.urlopen("http://neo4j:7474/", timeout=TIMEOUT) as r:
        if r.status != 200:
            problems.append(f"neo4j: HTTP {r.status}")
except Exception as e:
    problems.append(f"neo4j: unreachable ({type(e).__name__})")

# 4. kanban (read-only: it warns, it never acts)
try:
    out = subprocess.run(
        [HERMES_BIN, "kanban", "list", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    cards = json.loads(out.stdout or "[]")
    blocked = [c for c in cards if c.get("status") == "blocked"]
    ready = [c for c in cards if c.get("status") == "ready"]
    if blocked:
        ids = ", ".join(c["id"] for c in blocked)
        problems.append(
            f"kanban: {len(blocked)} card(s) BLOCKED (decision needed): {ids}"
        )
    if ready:
        ids = ", ".join(c["id"] for c in ready)
        problems.append(f"kanban: {len(ready)} card(s) READY but not dispatched: {ids}")
except Exception as e:
    problems.append(f"kanban: read error ({type(e).__name__})")

if problems:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"[{ts}] ⚠️ Orchestrator heartbeat — problems:"]
    for p in problems:
        lines.append(f"  - {p}")
    msg = "\n".join(lines)
    print(msg)
    # push delivery is not available in this deployment (API server mode):
    # the alert also goes to a persistent log the orchestrator reads at the
    # start of every conversation
    try:
        with open(ALERT_LOG, "a") as f:
            f.write(msg + "\n")
    except Exception:
        pass
# all good -> empty stdout -> no message
