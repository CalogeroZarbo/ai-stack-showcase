# memory-sync — agentmemory → Neo4j, plus memory governance

The fleet's memory has two layers:

- **agentmemory** — the shared text store (episodic / procedural / semantic
  facts, semantic search). Every agent reads and writes it.
- **Neo4j** — the structural layer: entities and relations extracted from
  those facts, for multi-hop questions ("which memories mention X, who wrote
  them, what does X depend on").

Rule: **never raw conversation text in Neo4j** — only entities and structural
relations. Facts in agentmemory are already distilled (1–2 lines), so they
travel as properties of a `:Memory` node; the value of the graph is the
entity layer extracted from them.

## sync.py — the single writer to the graph

For every memory (`GET /agentmemory/memories`):

1. `MERGE (m:Memory {id})` with title / content / type / project / timestamps
2. `MERGE (a:Agent {id})` + `(m)-[:WRITTEN_BY]->(a)` (provenance)
3. extract entities → `MERGE (e:Entity {name})` + `(m)-[:MENTIONS {kind}]->(e)`
4. if the fact has a project: `(m)-[:ABOUT]->(p:Entity)`

Everything is `MERGE`, so the sync is idempotent. `:Memory` nodes whose id no
longer exists in agentmemory are pruned (never when the fetch came back empty,
never with `--limit`).

**Entity extraction, two tiers:**

- **v1, rule-based** — [`vocabulary.json`](vocabulary.json) is a controlled
  vocabulary `{category: {term: canonical_name}}`; case-insensitive substring
  match. Deterministic, zero GPU, instant.
- **v2, LLM (`--llm`)** — one call per batch of 10 memories against the
  locally loaded model: per-memory entities (precise `MENTIONS`) plus
  cross-entity relations stored as `RELATED {type}` with a validated
  whitelist (`USES`, `CONNECTS_TO`, `PART_OF`, `DEPENDS_ON`, `FIXES`,
  `CONFIGURES`, `RUNS_IN` — no invented types). The prompt carries the
  canonical vocabulary so the model reuses names instead of inventing
  variants. Thinking is disabled (`enable_thinking: false`): on long prompts a
  thinking model spends the whole budget on reasoning and returns empty
  content; extraction is mechanical.

**Entity drift:** A one-shot merge job (dry-run by
default) folds variant nodes into the canonical one according to
the `aliases` map, moving `MENTIONS` / `ABOUT` / `RELATED` edges and dropping
self-loops. The same alias map is applied as a last hop inside `sync.py`, so a
later LLM run can never resurrect a merged variant. Only identical meanings
are aliases: two different models are never merged.

**Node convention:** all entities are `:Entity` + a `kind` property, no
secondary labels — a `MERGE` with a secondary label would miss the seed node
and trip the `name IS UNIQUE` constraint.

## Gating — no GPU work when there is nothing to do

A gate script runs the LLM sync only when at least one memory
is newer than the last sync (it also compares ids, because deletions at the
source don't move timestamps). It reuses whatever model the scheduler has
loaded (read live from `/health`), so the request just queues — no eviction,
no model switch. It is kicked after every write, with a slow cron as the
safety net.

## Dream cycle — consolidation

> The consolidation and governance jobs in this section and the next are
> described here; their implementation is kept private and is not part of
> this snapshot.

**Consolidation** — state-gated (not
clock-gated) consolidation of agentmemory: if the host was off all night, the
first tick after boot runs it.

1. gate on the last successful run; defer while the scheduler is busy (it
   never competes with live work)
2. embed the latest memories on the CPU embedding server
3. greedy cosine clustering
4. one LLM call per multi-member cluster: MERGE (write a consolidated fact)
   or KEEP (distinct facts)
5. apply via the agentmemory evolve/forget API — a full before/after snapshot
   is written to `audit/` **before** anything is mutated

Dry-run by default; `--apply` to mutate.

**Hot-memory review** — a weekly pass over the agents'
always-in-context memory files. It **never writes them**: it proposes
KEEP / MERGE / DEMOTE per entry (DEMOTE = task progress that belongs in
agentmemory, not in the prompt) and sends the proposal for human approval;
the orchestrator applies only what was approved.

## Governance: supersede and forget (never delete)

- **Supersede** — when a new fact replaces an old one, the old one stops competing in recall
  but is not deleted: append-only ledger + `SUPERSEDED_BY` edge in Neo4j.
- **Forget** — a forgetting curve: old observations that were *never* recalled move to a cold
  ledger and are excluded from recall, but stay in both stores. When nothing
  hot matches, the recall hook still injects the best cold hit, tagged as a
  weak signal. It runs monthly.
- **Recovery** — disaster recovery: the
  graph holds every memory's content, so it can re-ingest agentmemory after a
  store loss. This happened once — a recreate wiped a store that lived inside
  the container — which is why the store now sits on named volumes declared
  `external` in compose (immune to `compose down -v`).

## Usage

```bash
cd memory-sync
uv run --with neo4j python sync.py --dry-run --verbose     # v1: extract + count, no Neo4j
uv run --with neo4j python sync.py --agent regina          # v1: real sync
uv run --with neo4j python sync.py --llm --agent regina    # v2: LLM entities + relations
```

Environment (defaults in brackets): `AGENTMEMORY_URL` [http://agentmemory:3111],
`NEO4J_URI` [bolt://neo4j:7687], `NEO4J_USERNAME` [neo4j], `NEO4J_PASSWORD`
[read from `../.env`], `LLM_BASE_URL` [http://llama-scheduler:8083/v1].

## Example multi-hop queries

```cypher
// Which memories mention a given entity, and in which project?
MATCH (m:Memory)-[:MENTIONS]->(e:Entity {name:"agentmemory"})
RETURN m.project, m.title

// Who wrote the facts about a project?
MATCH (m:Memory)-[:ABOUT]->(:Entity {name:"llama-scheduler"})
MATCH (m)-[:WRITTEN_BY]->(a:Agent)
RETURN a.name, count(*) AS facts

// Relations extracted by the LLM
MATCH (a:Entity)-[r:RELATED]->(b:Entity)
RETURN a.name, r.type, b.name
```
