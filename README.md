# ai-stack

> **Showcase repository.** A curated snapshot of a private project that is in active development. The commit history is not included.

A self-hosted AI platform on a single dual-GPU workstation: local LLM
inference, a fleet of agents with an orchestrator and isolated workers, a
shared memory layer (text store + knowledge graph), and the governance around
them — egress control, least-privilege networks, integrity canaries,
human-approval gates. Everything runs under Docker Compose and every model call
stays on the machine.

## Why it exists

It is a working lab for the questions an organisation hits when it moves from
"a chatbot" to "agents that do work":

- **Where does an agent's authority end?** Trust boundaries enforced by the
  container runtime (mounts, networks, sockets), not by prompts.
- **How do agents share what they learn** without polluting each other's
  context, and how does that memory stay correct over time (supersede, forget,
  consolidate — never silently delete)?
- **How do you run serious models locally** on consumer hardware, with one
  GPU queue shared by interactive chat, background agents and memory jobs?
- **How do you know the model you are running is still the model you think
  it is?**

## Architecture

```mermaid
flowchart LR
    subgraph users[Users]
        UI[Open WebUI]
        TG[Telegram]
    end

    subgraph core[ai_stack_net — core services]
        SCHED[llama-scheduler<br/>routing · tool-call conversion · cost tracking]
        EMB[embedding-server<br/>CPU only]
        AM[(agentmemory<br/>text store)]
        NEO[(Neo4j<br/>knowledge graph)]
        ORCH[orchestrator<br/>hermes-agent-core]
        TOOLS[SearXNG · Vane · Docling]
    end

    subgraph engines[GPU backends]
        LCPP[llama.cpp router]
        MOE[MoE engine<br/>layer-split on 2 GPUs]
    end

    subgraph wnet[worker_net]
        W[vertical worker<br/>one project dir only]
    end

    subgraph snet[social_net]
        SOC[public chat twin<br/>chat-only toolset]
    end

    PROXY[egress proxy<br/>default-deny whitelist]
    BOARD[(shared kanban board)]

    UI --> SCHED
    UI --> ORCH
    TG --> SOC
    ORCH --> SCHED
    ORCH --> AM
    ORCH -- dispatch --> BOARD
    W -- claim --> BOARD
    W --> SCHED
    W --> AM
    SOC --> SCHED
    SCHED --> LCPP
    SCHED --> MOE
    AM --> EMB
    AM -. memory-sync .-> NEO
    ORCH & W & SOC -. outbound .-> PROXY
```

### Components

| Layer | What | Notes |
|---|---|---|
| Inference | [llama-scheduler](https://github.com/CalogeroZarbo/llama-scheduler-showcase) | FastAPI proxy in front of llama.cpp's router and two MoE engines; one OpenAI-compatible endpoint for the whole stack |
| Embeddings | llama.cpp on CPU (Qwen3-Embedding-0.6B) | separate container so embeddings never evict the main model |
| Agents | [Hermes Agent](https://github.com/NousResearch/hermes-agent) ×3 | orchestrator, vertical worker, public twin — same image, three trust levels |
| Memory | [agentmemory](https://github.com/rohitg00/agentmemory) + Neo4j + [`memory-sync/`](memory-sync) | shared facts + entity graph + consolidation/governance jobs |
| Tools | Open WebUI, SearXNG, Vane, Docling | chat, metasearch, AI search, document parsing |
| Security | squid egress proxy, isolated networks | [`security/egress/`](security/egress), [`AGENTS.md`](AGENTS.md) |
| Observability | [`metrics/`](metrics), [`orchestrator/heartbeat.py`](orchestrator/heartbeat.py), daily capability canary | silent-when-healthy watchdogs |

## Design choices and trade-offs

**Isolation by construction, not by instruction.** The three agent containers
run the same image with very different powers. The orchestrator gets the
Docker socket and the home directory (it is the control plane and does
self-healing). A vertical worker sees exactly one project directory, the
shared kanban board and two hook scripts; its network contains only the
scheduler, agentmemory and the orchestrator, so the graph database and the
chat UI are *physically unreachable*. The public chat twin has its own volume,
no host mounts, no API server, a chat-only toolset, and a network whose only
other member is the scheduler. A prompt injection can make an agent *want* to
do something; the compose file decides what it *can* do.
*Trade-off:* the orchestrator's Docker socket is a deliberate, documented
exception for a single-owner lab, fenced by the rules in [`AGENTS.md`](AGENTS.md).

**Egress: observe first, then enforce.** All agents go out through squid. It
ran for a week in allow-all mode with full access logs, the whitelist was built
from the observed inventory, then flipped to default-deny with banned
destinations (cloud metadata endpoints) matched first. Enforcing blind breaks
things; observing forever protects nothing.

**One GPU queue, many clients.** Interactive chat, background agents and
memory jobs share the same local model. The scheduler loads one model at a
time and everything else is engineered around not evicting it: embeddings run
on CPU in their own container, memory jobs read the *currently loaded* model
from `/health` instead of hard-coding one, background jobs defer while the
scheduler is busy, and agentmemory runs with low fan-out and long timeouts so
it does not trip the scheduler's in-flight cap during saturation.
*Trade-off:* latency for background work in exchange for never disturbing
interactive work.

**Dual GPU, asymmetric.** An RTX 5090 (32 GB) and an RTX 5070 Ti (16 GB). The
MoE engine splits layers across both cards and each card caches experts only
for its own layers; adding the second card gave **~+49% decode tok/s**. Boot
order matters: auxiliary GPU services start before the engine, which sizes its
expert cache on the VRAM that is free at boot. A service that needs one
specific card is pinned by GPU UUID — `count: 1` once picked the wrong card by
PCI order and the server silently fell back to CPU.

**Memory has a lifecycle.** agentmemory is the shared store (every agent reads
and writes it; a pre-LLM hook injects relevant memories each turn, with an
explicit "may be stale, verify" header). Neo4j holds the entity graph built by
a single writer. On top: a state-gated *dream cycle* that clusters and merges
near-duplicates (audit snapshot written before any mutation), *supersession*
(replaced facts stop competing in recall but stay in history), and a
*forgetting curve* (never-recalled old observations move to a cold tier that is
still reachable as a weak signal). Changes to the agents' always-in-context
memory are only ever *proposed* and need human approval. Details in
[`memory-sync/README.md`](memory-sync/README.md): this snapshot includes the graph
sync, while the consolidation and governance jobs are kept private.

**Trust the model, but verify.** A capability canary (kept private)
runs a frozen set of GSM8K items and instruction probes against the production
model every day at temperature 0 and alerts when accuracy drops more than 15
points below a baseline that is only ever recorded by explicit approval. It is
the behavioural complement to the sha256 weight check in the scheduler: a
tampered or silently degraded model betrays itself by losing basic capability.

**Upgrades are a procedure.** Images are pinned. Local fixes to third-party
code live in a registry with an idempotent, fail-loud applier and a preflight
that must pass against the *new* image before an upgrade
([`hermes-custom-fixes/`](hermes-custom-fixes)). Upstream agentmemory is built
from a pinned tag plus a small patch set ([`agentmemory/`](agentmemory)).

**Silent when healthy.** Watchdogs ([`heartbeat.py`](orchestrator/heartbeat.py),
[`gateway-mem-watchdog.sh`](scripts/gateway-mem-watchdog.sh)) print nothing
when all is well and only speak when something needs a human.

## Fleet workflow

The orchestrator plans and dispatches; workers execute. Work moves through a
shared kanban board (a SQLite file bind-mounted at the same path into every
agent container): the brief lives in the card, the handoff in the completion
summary, a blocker becomes a blocked card with a question. Each worker's
contract is its SOUL, rendered from a fleet template that is kept private:
scope, credentials it may use (scoped copies, never the full file), what it
may write to shared memory, the FAIL convention, and how it grows skills
(`candidate-*` skills that the orchestrator reviews before promotion).
Onboarding a new vertical is [`fleet/bootstrap-worker.sh`](fleet/bootstrap-worker.sh).

## Repository layout

```
ai-stack/
├── docker-compose.yml          # the stack (curated)
├── .env.example                # host paths + secrets template
├── AGENTS.md                   # operating contract for agents on this tree
├── agentmemory/                # upstream build: pinned tag + patches + offline runtime
├── memory-sync/                # agentmemory → Neo4j sync + memory lifecycle design
├── neo4j/                      # schema + label init
├── fleet/                      # worker bootstrap (scoped credentials), identity plugin
├── social-seed/                # chat-only config of the public twin
├── hermes-custom-fixes/        # registry + preflight for patches to the agent image
├── security/egress/            # squid whitelist (default-deny)
├── orchestrator/               # heartbeat watchdog
├── metrics/                    # NVML/CPU/RAM sampler → SQLite
└── scripts/                    # agentmemory health check, gateway memory watchdog
```

## Running it

Requirements: Docker with the NVIDIA Container Toolkit, NVIDIA GPU(s), a
checkout of [llama-scheduler](https://github.com/CalogeroZarbo/llama-scheduler-showcase)
next to this repository (in a directory named `llama-scheduler`), model weights and engine builds on disk.

```bash
git clone https://github.com/CalogeroZarbo/ai-stack-showcase.git ai-stack
git clone https://github.com/CalogeroZarbo/llama-scheduler-showcase.git llama-scheduler
cd ai-stack

cp .env.example .env                 # set host paths and generate secrets
cp searxng/.env.example searxng/.env
./agentmemory/fetch-and-patch.sh     # upstream agentmemory + local patches

for v in hermes-home worker-home agentmemory-data agentmemory-kv; do
  docker volume create ai-stack_$v   # external on purpose: immune to `down -v`
done

docker compose up -d
curl -s localhost:8083/health        # scheduler
```

This is a snapshot of a personal lab, not a turnkey product: model paths,
engine builds and the agents' own configuration (profiles, prompts, skills, tokens)
live outside the repository.

## License

MIT — see [LICENSE](LICENSE). Third-party components keep their own licenses;
the agentmemory patches apply to Apache-2.0 upstream code.
