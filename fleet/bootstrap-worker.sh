#!/bin/bash
# Bootstrap the HERMES_HOME volume of a containerized vertical worker.
# Idempotent, no restarts. Creates the worker profile inside the container's
# docker volume with the fleet contract (SOUL), the identity plugin, the
# memory hooks and a SCOPED credentials file (only the keys the vertical needs).
#
# Usage:
#   WORKER=vertical-worker VERTICAL=acme PROJECT_DIR=/path/to/acme \
#   STACK_DESC="Django + Postgres" CRED_KEYS="crm" SOUL_TEMPLATE=/path/to/SOUL.template.md \
#   ./fleet/bootstrap-worker.sh
set -euo pipefail

: "${WORKER:?set WORKER (profile name, e.g. vertical-worker)}"
: "${VERTICAL:?set VERTICAL (project tag, e.g. acme)}"
: "${PROJECT_DIR:?set PROJECT_DIR (the ONLY project dir the worker mounts)}"
STACK_DESC="${STACK_DESC:-see the project README}"
CRED_KEYS="${CRED_KEYS:-}"           # space-separated keys of .agent-credentials.json
MODEL="${MODEL:-flash-next}"         # llama-scheduler role alias
HERMES_IMAGE="${HERMES_IMAGE:-nousresearch/hermes-agent:v0.23.4}"

AI="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
SEED="$AI/fleet/worker-seed"
# The worker contract (SOUL template) is not part of the public snapshot.
SOUL_TEMPLATE="${SOUL_TEMPLATE:-$SEED/SOUL.template.md}"
[ -f "$SOUL_TEMPLATE" ] || { echo "SOUL template not found: $SOUL_TEMPLATE (set SOUL_TEMPLATE)" >&2; exit 1; }
VOL="ai-stack_${WORKER}-home"
RENDER="$(mktemp -d)"; trap 'rm -rf "$RENDER"' EXIT

# 1. dedicated API key (never reuse the orchestrator's HERMES_API_KEY)
KEY_VAR="$(echo "${WORKER}" | tr 'a-z-' 'A-Z_')_API_KEY"
if ! grep -q "^${KEY_VAR}=" "$AI/.env"; then
  umask 077; printf '%s=%s\n' "$KEY_VAR" "$(openssl rand -hex 32)" >> "$AI/.env"
  echo "$KEY_VAR generated in .env"
fi

# 2. shared fleet board (the ONLY cross-container state besides agentmemory)
mkdir -p "$AI/fleet/kanban"

# 3. render the SOUL from the fleet template
python3 - "$SOUL_TEMPLATE" "$RENDER/SOUL.md" <<PYEOF
import sys
tpl = open(sys.argv[1]).read()
out = (tpl.replace('{{WORKER}}', '${WORKER}')
          .replace('{{VERTICAL}}', '${VERTICAL}')
          .replace('{{PROJECTS}}', '${PROJECT_DIR}')
          .replace('{{STACK}}', '''${STACK_DESC}''')
          .replace('{{CREDENTIALS}}', '${CRED_KEYS:-none}'))
open(sys.argv[2], 'w').write(out)
PYEOF

# 4. scoped credentials: copy ONLY the requested keys, never the full file
python3 - "$AI/.agent-credentials.json" "$RENDER/credentials.json" $CRED_KEYS <<'PYEOF'
import json, os, sys
src, dst, keys = sys.argv[1], sys.argv[2], sys.argv[3:]
full = json.load(open(src)) if keys else {}
out = {'_comment': 'scoped credentials — the full file is off-limits to workers'}
out.update({k: full[k] for k in keys})
json.dump(out, open(dst, 'w'), indent=2)
os.chmod(dst, 0o600)
PYEOF

# 5. volume + bootstrap inside a throwaway container (same image as the worker)
docker volume create "$VOL" >/dev/null
docker rm -f "${WORKER}-bootstrap" >/dev/null 2>&1 || true
docker run -d --name "${WORKER}-bootstrap" -v "$VOL":/opt/data \
  -v "$SEED":/seed:ro -v "$RENDER":/render:ro "$HERMES_IMAGE" sleep 900
for _ in $(seq 1 30); do   # wait for the image's first-boot hook to write config.yaml
  docker exec "${WORKER}-bootstrap" test -f /opt/data/config.yaml && break
  sleep 2
done
docker exec "${WORKER}-bootstrap" sh -c 'chown -R 1000:1000 /opt/data'

docker exec -u 1000:1000 \
  -e WORKER="$WORKER" -e MODEL="$MODEL" -e PROJECT_DIR="$PROJECT_DIR" -e AI="$AI" \
  "${WORKER}-bootstrap" sh -c 'set -e
  P=/opt/data/profiles/$WORKER
  [ -d "$P" ] || hermes profile create "$WORKER" --no-skills >/dev/null

  # profile config: local model, memory hooks (capture + per-turn recall)
  cat > $P/config.yaml <<EOF
model:
  provider: custom
  base_url: http://llama-scheduler:8083/v1
  api_key: local
  default: $MODEL
terminal:
  cwd: $PROJECT_DIR
approvals:
  mode: "off"
hooks:
  on_session_start:
    - command: python3 $AI/scripts/agentmemory-trace.py
  post_tool_call:
    - command: python3 $AI/scripts/agentmemory-trace.py
  on_session_end:
    - command: python3 $AI/scripts/agentmemory-trace.py
  pre_llm_call:
    - command: python3 $AI/scripts/agentmemory-recall.py
EOF

  # ROOT config of the home: the embedded dispatcher reads dispatch_profiles
  # here, so this container claims ONLY its own kanban cards.
  cat > /opt/data/config.yaml <<EOF
model:
  provider: custom
  base_url: http://llama-scheduler:8083/v1
  api_key: local
  default: $MODEL
kanban:
  dispatch_profiles: ["$WORKER"]
  auto_decompose: false
approvals:
  mode: "off"
EOF

  cp /render/SOUL.md $P/SOUL.md
  cp /render/credentials.json $P/credentials.json && chmod 600 $P/credentials.json
  mkdir -p /opt/data/plugins && cp -r /seed/plugins/model-providers /opt/data/plugins/
  mkdir -p /opt/data/logs /opt/data/cache/agentmemory-recall
  echo BOOTSTRAP_OK
'
docker rm -f "${WORKER}-bootstrap" >/dev/null
echo "bootstrap complete: $WORKER ($VOL)"
