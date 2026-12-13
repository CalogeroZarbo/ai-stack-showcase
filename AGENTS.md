# AGENTS.md — operating contract for agents working on this stack

Applies to every agent that touches this tree: the orchestrator, the vertical
workers, and coding agents (Pi, Cline, Claude Code, …).

## Docker control (hard rules)

The orchestrator container has the Docker socket mounted read-write. This is
deliberate — a single-owner home lab, where everything is recreatable from
compose + build code — but the following rules are absolute:

1. **Never** mount the host root partition, or anything outside the owner's
   home directory, into any container. If a task seems to require it, stop
   and ask.
2. **Never** create, modify or delete anything outside the home directory on
   the host filesystem (no writes to `/etc`, `/var`, `/usr`, `/opt`, …).
   Container operations through Docker are allowed; host-filesystem surgery
   is not.
3. Allowed without asking: `docker ps/logs/inspect/stats`, `docker restart`,
   `docker compose up -d` / recreate for services of this compose project.
   `docker system prune`, `docker volume rm`, and removing containers that do
   not belong to a known compose project require explicit approval.
4. After any restart/recreate, verify the service came back (health check)
   before reporting success.

## Working rules

- `config.yaml` / `models.ini` of llama-scheduler are read at startup: apply
  them with a **recreate**, not a restart.
- Irreversible or out-of-scope action → stop and ask (workers: block the
  kanban card with the question). Headless agents never guess on an
  irreversible choice.
- **FAIL convention:** an approach that fails after serious effort is logged
  as `FAIL: <what was tried, on what, why it does not work>` on the card and in
  agentmemory. The orchestrator searches `FAIL <topic>` before dispatching new
  work, so dead ends are not handed out twice.
