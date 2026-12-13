# hermes-custom-fixes — registry of local modifications to the agent image

**Rule:** when the `hermes-agent` image is upgraded, run the preflight below
and re-apply every active fix *before* recreating the containers. A plain
`docker compose up -d` on a new image silently drops local modifications.

The three services that share the image (orchestrator, vertical worker,
public twin) are pinned to the same semver tag and are bumped together.
Upgrade procedure: tag the current pin as rollback, pull the new tag, run the
preflight against it, bump the pin for all three services, recreate.

`apply-fixes.py` is idempotent and fail-loud: it rewrites the target file only
when every active fix's anchor is found exactly once; otherwise it prints what
is missing and exits non-zero without touching anything.

## Active fixes

### 0002 — chat/completions: strip trailing empty assistant turns

- **Problem:** Open WebUI ≥ 0.13.1 with native function calling appends
  hidden tool-result stubs after the user turn (upstream regression). The
  gateway drops the tool rows but keeps the empty assistant stubs, so the last
  message is an empty assistant turn → `400 "No user message found in
  messages"` on *every resumed chat* (fresh chats work). Reproduced by
  replaying the exact browser payload and isolating fields.
- **Fix:** drop trailing assistant turns with no visible payload before the
  user-message extraction.
- **Patch:** [`fixes/0002-strip-trailing-empty-assistant.patch`](fixes/0002-strip-trailing-empty-assistant.patch)
- **Mount:** the patched module is bind-mounted read-only into the
  orchestrator. The mount is **version-coupled**: mounting a file derived from
  one image over a different image silently reverts upstream changes to that
  module. Re-derive it on every upgrade (preflight below).
- **Rollback:** comment the mount line in `docker-compose.yml` and recreate.

### 0001 — SSE reasoning-only-stop fallback — RETIRED

Open WebUI showed the thinking box and then an empty answer when the model
ended a turn with all output classified as reasoning. Upstream later shipped an
equivalent fallback (`content_sent` tracking), so the fix was retired: mounting
the old file would now *revert* upstream code. `apply-fixes.py` keeps a
regression probe — the preflight fails on purpose if the upstream marker
disappears, which means 0001 must be re-derived from
[`fixes/0001-sse-reasoning-only-fallback-content.patch`](fixes/0001-sse-reasoning-only-fallback-content.patch).

## Upgrade trap (not a mounted fix): the API server silently disappears

After one image upgrade the OpenAI-compatible endpoint died: port 8642 was no
longer listening and the gateway log only said `No messaging platforms
enabled`.

- **Cause:** with multiplexed profiles the image resolves `API_SERVER_KEY`
  through a fail-closed, per-profile secret scope. Process env exposes
  `API_SERVER_ENABLED/HOST/PORT` but deliberately *not* the key (it is a
  credential), and a miss in the scope does not fall back to `os.environ`. A
  key passed only via compose `environment:` is invisible → the platform is
  never enabled.
- **Fix:** write the key into the default profile's `.env` inside the
  `hermes-home` volume (survives recreates and upgrades):

      docker exec hermes-agent-core sh -c 'umask 077; printf "API_SERVER_KEY=%s\n" "$API_SERVER_KEY" >> /opt/data/.env'
      docker compose restart hermes-agent-core

  Keep the compose env var too: it feeds non-multiplexed paths and stops the
  boot hook from generating a divergent key.
- **General rule:** under multiplexing, a credential in env is *not*
  equivalent to an entry in the profile's `.env`. Check `/opt/data/.env` after
  every image bump.

## Preflight before every image upgrade

```bash
# 1. extract the module from the NEW image without stopping anything
docker create --name tmp-hermes-preflight nousresearch/hermes-agent:<new-tag> true
docker cp tmp-hermes-preflight:/opt/hermes/gateway/platforms/api_server_openai_routes.py ./new.orig.py
docker rm tmp-hermes-preflight

# 2. check that every active fix still applies
python3 apply-fixes.py --dry-run ./new.orig.py

# 3a. OK  -> generate the file that compose mounts
cp ./new.orig.py ./api_server_openai_routes.<new-tag>.patched.py
python3 apply-fixes.py ./api_server_openai_routes.<new-tag>.patched.py
#     then point the mount in docker-compose.yml at it and bump the image pin
# 3b. FAIL -> anchors moved: do NOT upgrade; re-derive the fix from fixes/*.patch
```

The generated `*.patched.py` / `*.orig.py` copies of the upstream module are
not part of this snapshot (they are third-party source); `apply-fixes.py`
regenerates them from the image.

## Other local customisations outside this folder

1. `custom-identity` model-provider plugin (per-profile `X-User-Email` header
   for the cost tracker) — lives in the `hermes-home` volume, survives image
   upgrades; watch for upstream changes to the provider-profile format.
2. Compose env vars (`API_SERVER_*`, `PATH` that keeps `/usr/sbin`,
   `HERMES_UID/GID`).
3. `config.yaml`, `SOUL.md`, skills, memory — all in the volume.
