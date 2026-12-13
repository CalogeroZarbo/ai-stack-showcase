# agentmemory (patched upstream build)

The shared memory service is upstream
[agentmemory](https://github.com/rohitg00/agentmemory) (Apache-2.0), built
from source at a pinned tag with a small local patch set. The upstream source
is **not** vendored here: `fetch-and-patch.sh` clones the tag and applies
[`patches/`](patches), producing `./src`, which is the compose build context.

```bash
./agentmemory/fetch-and-patch.sh          # -> agentmemory/src (v0.9.33 + patches)
docker compose build agentmemory
```

## Local patches

`0001-identity-header-and-legacy-builder.patch`

- **Identity header.** Every LLM call agentmemory makes (summaries, graph
  extraction, consolidation) goes to llama-scheduler. Upstream sends no caller
  identity, so all of that traffic showed up as "anonymous" in the per-profile
  cost tracking. The patch adds an `X-User-Email` header when
  `AGENTMEMORY_IDENTITY_EMAIL` is set (an identity tag, not a mailbox).
- **Legacy builder Dockerfile.** Same as upstream's Dockerfile, with the
  BuildKit-only `COPY --chmod` split into plain steps so the image builds on a
  Docker engine without buildx.

## Offline runtime

`runtime/worker-compose.offline.yaml` replaces the engine's worker manifest so
the state/http workers are loaded from binaries seeded into the data volume
(`path://` workers) instead of being resolved from the remote worker registry
at every boot. Reason: the registry being unreachable once took the memory
service down at boot. The pinned worker binaries are verified by sha256
before being seeded; they are not part of this repository.
