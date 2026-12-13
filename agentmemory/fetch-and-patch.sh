#!/bin/bash
# Fetch upstream agentmemory at the pinned tag and apply the local patches.
# The result (./src) is the build context used by docker-compose.yml.
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
UPSTREAM="${AGENTMEMORY_UPSTREAM:-https://github.com/rohitg00/agentmemory.git}"
TAG="${AGENTMEMORY_TAG:-v0.9.33}"

rm -rf "$HERE/src"
git clone --depth 1 --branch "$TAG" "$UPSTREAM" "$HERE/src"
for p in "$HERE"/patches/*.patch; do
  echo "applying $(basename "$p")"
  git -C "$HERE/src" apply --verbose "$p"
done
echo "ready: $HERE/src (agentmemory $TAG + local patches)"
