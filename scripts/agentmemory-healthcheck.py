#!/usr/bin/env python3
"""One-shot agentmemory health probe: auth, health, search, counts.

Written to disk because the chat client eats $() in pasted shell commands
(known pitfall). Run: python3 agentmemory-healthcheck.py
"""

import json
import urllib.request
import os

AI_STACK_DIR = os.environ.get(
    "AI_STACK_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ENV_FILE = AI_STACK_DIR + "/.env"
BASE = "http://agentmemory:3111"


def _token():
    import os
    import re

    sec = os.environ.get("AGENTMEMORY_SECRET")
    if sec:
        return sec
    with open(ENV_FILE) as f:
        for line in f:
            m = re.match(r"^\s*AGENTMEMORY_SECRET\s*=\s*(\S+)\s*$", line)
            if m:
                return m.group(1)
    return None


def call(path, payload=None):
    req = urllib.request.Request(BASE + path, method="POST" if payload else "GET")
    req.add_header("Authorization", "Bearer " + (_token() or ""))
    data = None
    if payload:
        data = json.dumps(payload).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data, timeout=10) as r:
            return r.status, r.read()[:2000].decode(errors="replace")
    except Exception as e:
        return "ERR", str(e)


for path, payload in [
    ("/agentmemory/health", None),
    ("/agentmemory/search", {"query": "open-webui upgrade", "limit": 3}),
]:
    st, body = call(path, payload)
    print(f"== {path} -> {st}")
    print(body[:1200])
    print()
