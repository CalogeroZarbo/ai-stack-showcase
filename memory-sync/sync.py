#!/usr/bin/env python3
"""memory-sync: agentmemory -> Neo4j structural sync (umem-006).

Exports distilled facts from the shared agentmemory layer and upserts
extracted entities + MENTIONS edges into the Neo4j graph.

Rule (per umem-006): never store raw conversation text in Neo4j.
agentmemory facts are already distilled 1-2 line statements, so they are
stored as Memory node properties; the graph value is the entity layer.

v1 = deterministic rule-based extraction (controlled vocabulary), no LLM,
no GPU cost. v2 (--llm) = LLM extraction: per-memory entities + cross-entity
relations (USES / CONNECTS_TO / PART_OF / DEPENDS_ON / FIXES / CONFIGURES /
RUNS_IN) via the local scheduler. Both modes are idempotent (all MERGE).

Prune (Phase 1a, default ON): Memory nodes whose id is no longer in agentmemory
are DETACH DELETEd, so source-side deletions propagate to the graph. Guarded:
never prunes on an empty fetch or a --limit run; disable with --no-prune.
Entity nodes are shared and never pruned here (Phase 1b handles them).

Usage:
  uv run --with neo4j python sync.py [--dry-run] [--agent NAME] [--limit N] [--verbose]
  uv run --with neo4j python sync.py --llm [--llm-batch 10] [--llm-url URL] [--llm-model NAME]

Env (optional, defaults in brackets):
  AGENTMEMORY_URL   [http://agentmemory:3111]
  NEO4J_URI         [bolt://neo4j:7687]
  NEO4J_USERNAME    [neo4j]
  NEO4J_PASSWORD    [required if not in .env; read from ai-stack/.env]
  LLM_BASE_URL      [http://llama-scheduler:8083/v1]
  LLM_MODEL         [flash-next]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("memory-sync")

HERE = Path(__file__).resolve().parent
DEFAULT_AGENTMEMORY_URL = "http://agentmemory:3111"
DEFAULT_NEO4J_URI = "bolt://neo4j:7687"

# category priority when a term matches several categories (keys = vocabulary.json sections)
CATEGORY_PRIORITY = ["projects", "services", "agents", "technologies"]


def load_vocabulary() -> dict[str, dict[str, str]]:
    """Load vocabulary.json -> {category: {term: canonical_name}}."""
    raw = json.loads((HERE / "vocabulary.json").read_text(encoding="utf-8"))
    return {cat: {k.lower(): v for k, v in terms.items()}
            for cat, terms in raw.items() if isinstance(terms, dict)}


def load_neo4j_password() -> str:
    """Read NEO4J_PASSWORD from env, falling back to ai-stack/.env."""
    pw = os.environ.get("NEO4J_PASSWORD")
    if pw:
        return pw
    env_file = HERE.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*NEO4J_PASSWORD\s*=\s*(\S+)\s*$", line)
            if m:
                return m.group(1)
    raise SystemExit("NEO4J_PASSWORD not set (env or ai-stack/.env)")


def load_agentmemory_secret() -> str | None:
    """Read AGENTMEMORY_SECRET from env, falling back to ai-stack/.env.

    The API requires a Bearer token once AGENTMEMORY_SECRET is configured
    (needed for the 0.0.0.0 viewer bind). Returns None if unset (open API).
    """
    sec = os.environ.get("AGENTMEMORY_SECRET")
    if sec:
        return sec
    env_file = HERE.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*AGENTMEMORY_SECRET\s*=\s*(\S+)\s*$", line)
            if m:
                return m.group(1)
    return None


def fetch_memories(base_url: str, limit: int | None) -> list[dict]:
    """GET /agentmemory/memories (paginated)."""
    secret = load_agentmemory_secret()
    memories: list[dict] = []
    offset = 0
    page_size = 100
    while True:
        url = f"{base_url}/agentmemory/memories?limit={page_size}&offset={offset}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {secret}"} if secret else {})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        page = data.get("memories", [])
        memories.extend(page)
        total = data.get("total", len(memories))
        offset += page_size
        if len(memories) >= total or not page:
            break
        if limit and len(memories) >= limit:
            memories = memories[:limit]
            break
    return memories


def extract_entities(text: str, vocab: dict[str, dict[str, str]]) -> list[dict]:
    """Rule-based extraction: controlled-vocabulary substring match.

    Returns [{name, kind}] deduped by canonical name, highest-priority
    category wins. Deterministic and idempotent.
    """
    low = text.lower()
    found: dict[str, str] = {}  # canonical name -> kind
    for cat in CATEGORY_PRIORITY:
        for term, canonical in vocab.get(cat, {}).items():
            if term in low and canonical not in found:
                found[canonical] = cat
    return [{"name": name, "kind": kind} for name, kind in found.items()]


DEFAULT_LLM_BASE_URL = "http://llama-scheduler:8083/v1"
DEFAULT_LLM_MODEL = "flash-next"
LLM_BATCH_SIZE = 10

# Whitelist of relation types the LLM may emit (validated, not invented).
RELATION_TYPES = [
    "USES", "CONNECTS_TO", "PART_OF", "DEPENDS_ON", "FIXES", "CONFIGURES", "RUNS_IN",
]

LLM_PROMPT = """You are an entity and relation extractor for a knowledge graph.

INPUT: a numbered list of short factual statements (each 1-2 lines) about a local
AI stack (projects, services, agents, technologies).

TASK:
1. For EACH statement, list the entities it mentions. Entity kinds:
   projects, services, agents, technologies.
2. List the RELATIONS between those entities that are stated or directly implied
   by the statements. Use ONLY these relation types:
   {relation_types}
   (USES = uses/depends-on for functionality, CONNECTS_TO = network/data flow,
   PART_OF = component of, DEPENDS_ON = runtime/build dependency,
   FIXES = bugfix for, CONFIGURES = configures behavior of,
   RUNS_IN = deployed inside)

RULES:
- Entity names: use the exact canonical name from the KNOWN ENTITIES list when the
  statement refers to something in that list. Only create a new name when the
  statement is clearly about something not in the list.
- Only relations supported by the statements. No speculation.
- If a statement has no entities or no relations, return empty lists for it.

KNOWN ENTITIES (canonical names by kind):
{known_entities}

STATEMENTS:
{statements}

Respond with ONLY valid JSON, no markdown, in exactly this shape:
{{
  "per_statement": [
    {{"index": 1, "entities": [{{"name": "...", "kind": "projects"}}]}},
    ...
  ],
  "relations": [
    {{"from": "...", "to": "...", "type": "USES"}}
  ]
}}"""


def _build_known_entities(vocab: dict[str, dict[str, str]]) -> str:
    """Canonical entity list for the prompt, by kind."""
    lines: list[str] = []
    for cat in CATEGORY_PRIORITY:
        names = sorted({canonical for canonical in vocab.get(cat, {}).values()})
        if names:
            lines.append(f"{cat}: " + ", ".join(names))
    return "\n".join(lines)


def _canonicalize(name: str, vocab: dict[str, dict[str, str]]) -> str:
    """Map an LLM-emitted name onto a canonical vocabulary name (if any)."""
    low = name.strip().lower()
    for cat in CATEGORY_PRIORITY:
        for term, canonical in vocab.get(cat, {}).items():
            if low == term or low == canonical.lower():
                return _alias(canonical, vocab)
    return _alias(name.strip(), vocab)


def _alias(name: str, vocab: dict[str, dict[str, str]]) -> str:
    """Final safety net (Phase 1b): exact-match alias map from vocabulary.json.

    Keeps merged variants from being resurrected by a later LLM extraction
    run (e.g. 'ACME' -> 'acme-platform'). One hop, no chains.
    """
    return vocab.get("aliases", {}).get(name.lower(), name)


def _vocab_kind(name: str, vocab: dict[str, dict[str, str]]) -> str | None:
    """Ground-truth kind of a name per the vocabulary (None if unknown)."""
    low = name.lower()
    for cat in CATEGORY_PRIORITY:
        if any(low == term or low == canonical.lower()
               for term, canonical in vocab.get(cat, {}).items()):
            return cat
    return None


def _extract_json(text: str) -> dict:
    """Parse the LLM reply: strip markdown fences, find the JSON object."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"no JSON object in LLM reply: {text[:200]!r}")
    return json.loads(text[start:end + 1])


def _norm_entities(raw_entities) -> list[dict]:
    """Normalize entity items: accept {name, kind} objects or bare strings.

    Returns [] if the input is not a list (guards against an LLM returning
    a string, which would otherwise be iterated char-by-char).
    """
    if not isinstance(raw_entities, list):
        return []
    out: list[dict] = []
    for ent in raw_entities:
        if isinstance(ent, dict):
            name, kind = ent.get("name"), ent.get("kind")
        elif isinstance(ent, str):
            name, kind = ent, "technologies"
        else:
            continue
        if name:
            out.append({"name": name, "kind": kind})
    return out


def llm_extract(
    memories: list[dict],
    vocab: dict[str, dict[str, str]],
    base_url: str,
    model: str,
    batch_size: int,
    verbose: bool,
) -> tuple[list[dict], list[dict]]:
    """LLM extraction (v2): per-memory entities + global relations.

    One call per batch of `batch_size` memories (keeps each call short enough
    for the single-slot scheduler). Returns (entities, relations):
      entities  = [{name, kind, memory_id}] (per-memory, for MENTIONS edges)
      relations = [{from, to, type}] (global, entity->entity)
    """
    known = _build_known_entities(vocab)
    entities: list[dict] = []
    relations: list[dict] = []
    seen_rel: set[tuple[str, str, str]] = set()

    for start in range(0, len(memories), batch_size):
        batch = memories[start:start + batch_size]
        statements = "\n".join(
            f"{i + 1}. {(m.get('title') or '').strip()} {(m.get('content') or '').strip()}"
            for i, m in enumerate(batch)
        )
        prompt = LLM_PROMPT.format(
            relation_types=", ".join(RELATION_TYPES),
            known_entities=known,
            statements=statements,
        )
        url = f"{base_url.rstrip('/')}/chat/completions"
        body = json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 4096,
            # Qwen3 thinking mode: with long prompts the model spends the whole
            # token budget on reasoning_content and returns empty content.
            # Disable thinking for this extraction task (it's mechanical).
            "chat_template_kwargs": {"enable_thinking": False},
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                # Cost-tracker identity: llama-scheduler classifies the call
                # under this identity instead of "anonymous".
                "X-User-Email": os.environ.get(
                    "LLM_IDENTITY", "owner@memory-sync"),
            })
        with urllib.request.urlopen(req, timeout=600) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        raw = data["choices"][0]["message"]["content"]
        if not raw or not raw.strip():
            raise ValueError(
                "LLM returned empty content (finish_reason="
                f"{data['choices'][0].get('finish_reason')}). "
                "If the model thinks, enable_thinking must be False.")
        if verbose:
            log.info("  LLM batch %d-%d ok (%d chars)",
                     start + 1, start + len(batch), len(raw))

        parsed = _extract_json(raw)

        # Per-statement entities -> per-memory entities (canonicalized)
        for item in parsed.get("per_statement", []):
            idx = item.get("index")
            if not isinstance(idx, int) or not (1 <= idx <= len(batch)):
                continue
            mem = batch[idx - 1]
            mid = mem.get("id")
            if not mid:
                continue
            for ent in _norm_entities(item.get("entities", [])):
                name, kind = ent["name"], ent["kind"]
                if kind not in CATEGORY_PRIORITY:
                    continue
                canonical = _canonicalize(name, vocab)
                # Vocabulary kind is ground truth; LLM kind only for new entities
                entities.append({
                    "name": canonical,
                    "kind": _vocab_kind(canonical, vocab) or kind,
                    "memory_id": mid,
                })

        # Global relations (whitelist-validated, canonicalized, deduped)
        for rel in parsed.get("relations", []):
            rtype = rel.get("type")
            src, dst = rel.get("from"), rel.get("to")
            if not src or not dst or rtype not in RELATION_TYPES:
                continue
            key = (_canonicalize(src, vocab), _canonicalize(dst, vocab), rtype)
            if key in seen_rel:
                continue
            seen_rel.add(key)
            relations.append({"from": key[0], "to": key[1], "type": rtype})

    return entities, relations


def sync(
    base_url: str,
    neo4j_uri: str,
    neo4j_user: str,
    neo4j_password: str,
    agent: str,
    limit: int | None,
    dry_run: bool,
    verbose: bool,
    use_llm: bool = False,
    llm_url: str = DEFAULT_LLM_BASE_URL,
    llm_model: str = DEFAULT_LLM_MODEL,
    llm_batch: int = LLM_BATCH_SIZE,
    prune: bool = True,
) -> dict:
    from neo4j import GraphDatabase

    vocab = load_vocabulary()
    memories = fetch_memories(base_url, limit)
    log.info("fetched %d memories from %s", len(memories), base_url)

    # v2: LLM extraction (per-memory entities + global relations)
    llm_entities: list[dict] = []
    relations: list[dict] = []
    if use_llm:
        llm_entities, relations = llm_extract(
            memories, vocab, llm_url, llm_model, llm_batch, verbose)
        log.info("LLM extraction: %d entities, %d relations",
                 len(llm_entities), len(relations))

    now = datetime.now(timezone.utc).isoformat()
    stats = {"memories": 0, "entities_new": 0, "mentions": 0, "skipped": 0,
             "relations": len(relations)}

    if dry_run:
        # No writes in dry-run: extract + count only. For the prune report
        # we still read the graph (read-only) when a real password exists.
        for mem in memories:
            mid = mem.get("id")
            if not mid:
                stats["skipped"] += 1
                continue
            text = f"{mem.get('title','')} {mem.get('content','')}"
            entities = extract_entities(text, vocab)
            if use_llm:
                seen = {e["name"] for e in entities}
                for le in llm_entities:
                    if le["memory_id"] == mid and le["name"] not in seen:
                        entities.append({"name": le["name"], "kind": le["kind"]})
                        seen.add(le["name"])
            if verbose:
                log.info("  %s -> %s", mid, [e["name"] for e in entities])
            stats["memories"] += 1
            stats["mentions"] += len(entities)
        if prune and neo4j_password != "dry-run" and not limit:
            live_ids = {m["id"] for m in memories if m.get("id")}
            if live_ids:
                from neo4j import GraphDatabase
                driver = GraphDatabase.driver(
                    neo4j_uri, auth=(neo4j_user, neo4j_password))
                try:
                    with driver.session() as session:
                        doomed = session.run(
                            "MATCH (m:Memory) WHERE NOT m.id IN $ids "
                            "RETURN m.id AS id", ids=sorted(live_ids)).data()
                    stats["pruned"] = len(doomed)  # would-be deletions
                finally:
                    driver.close()
        return stats

    driver = GraphDatabase.driver(neo4j_uri, auth=(neo4j_user, neo4j_password))
    try:
        with driver.session() as session:
            for mem in memories:
                mid = mem.get("id")
                if not mid:
                    stats["skipped"] += 1
                    continue
                title = (mem.get("title") or "")[:500]
                content = (mem.get("content") or "")[:1000]
                mtype = mem.get("type") or "fact"
                project = mem.get("project") or ""
                strength = mem.get("strength")
                created = mem.get("createdAt") or ""
                updated = mem.get("updatedAt") or ""

                entities = extract_entities(f"{title} {content}", vocab)
                if use_llm:
                    # Union: rule-based first (deterministic), LLM adds new ones
                    seen = {e["name"] for e in entities}
                    for le in llm_entities:
                        if le["memory_id"] == mid and le["name"] not in seen:
                            entities.append({"name": le["name"], "kind": le["kind"]})
                            seen.add(le["name"])
                if verbose:
                    log.info("  %s -> %s", mid, [e["name"] for e in entities])

                # Memory node (distilled fact, not raw conversation)
                session.run(
                    """
                    MERGE (m:Memory {id: $id})
                    SET m.title = $title,
                        m.content = $content,
                        m.type = $type,
                        m.project = $project,
                        m.strength = $strength,
                        m.created_at = $created,
                        m.updated_at = $updated,
                        m.synced_at = $now
                    """,
                    id=mid, title=title, content=content, type=mtype,
                    project=project, strength=strength, created=created,
                    updated=updated, now=now,
                )

                # Written-by provenance (Agent node; id unique per schema)
                session.run(
                    """
                    MATCH (m:Memory {id: $id})
                    MERGE (a:Agent {id: $agent})
                    SET a.name = $agent
                    MERGE (m)-[:WRITTEN_BY]->(a)
                    """,
                    id=mid, agent=agent,
                )

                # Entities + MENTIONS edges
                for ent in entities:
                    session.run(
                        """
                        MERGE (e:Entity {name: $name})
                        SET e.kind = $kind,
                            e.last_seen = $now
                        MATCH (m:Memory {id: $id})
                        MERGE (m)-[:MENTIONS {kind: $kind}]->(e)
                        """,
                        name=ent["name"], kind=ent["kind"], id=mid, now=now,
                    )
                    stats["mentions"] += 1

                # Project link (structural, from the fact's project field).
                # Seed nodes use :Entity + kind property (no secondary label),
                # so MERGE on :Entity alone to match them (avoids the
                # entity_unique name constraint).
                if project:
                    session.run(
                        """
                        MERGE (p:Entity {name: $project})
                        SET p.kind = 'projects', p.last_seen = $now
                        MATCH (m:Memory {id: $id})
                        MERGE (m)-[:ABOUT]->(p)
                        """,
                        project=project, now=now, id=mid,
                    )

                stats["memories"] += 1

            # v2: cross-entity relations (global, MERGE = idempotent).
            # One generic type RELATED (Cypher MERGE needs a fixed type);
            # the semantic type lives in the `type` property.
            for rel in relations:
                session.run(
                    """
                    MERGE (s:Entity {name: $src})
                    MERGE (t:Entity {name: $dst})
                    MERGE (s)-[r:RELATED]->(t)
                    SET r.type = $type, r.source = 'memory-sync-llm', r.synced_at = $now
                    """,
                    src=rel["from"], dst=rel["to"], type=rel["type"], now=now,
                )

            # Count new entities for reporting
            r = session.run("MATCH (e:Entity) RETURN count(*) AS c").single()
            stats["entity_total"] = r["c"]

            # Prune (Phase 1a): Memory nodes whose id no longer exists in
            # agentmemory (deleted at the source). sync.py used to be
            # MERGE-only, so deletions never propagated and orphan nodes
            # accumulated with all their MENTIONS/WRITTEN_BY/ABOUT edges.
            # Safety: never prune on an empty fetch (API hiccup must not
            # wipe the graph); Entity nodes are shared, they stay.
            live_ids = {m["id"] for m in memories if m.get("id")}
            if prune and live_ids and not limit:
                doomed = session.run(
                    "MATCH (m:Memory) WHERE NOT m.id IN $ids RETURN m.id AS id",
                    ids=sorted(live_ids),
                ).data()
                doomed_ids = [d["id"] for d in doomed]
                if doomed_ids:
                    if dry_run:
                        log.info("prune DRY-RUN: would delete %d orphan Memory nodes",
                                 len(doomed_ids))
                    else:
                        d = session.run(
                            "UNWIND $ids AS id "
                            "MATCH (m:Memory {id: id}) DETACH DELETE m "
                            "RETURN count(*) AS c",
                            ids=doomed_ids,
                        ).single()
                        log.info("pruned %d orphan Memory nodes", d["c"])
                stats["pruned"] = len(doomed_ids)
    finally:
        driver.close()

    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description="agentmemory -> Neo4j structural sync")
    ap.add_argument("--dry-run", action="store_true", help="extract + count, no writes")
    ap.add_argument("--agent", default=os.environ.get("AGENT_ID", "regina"),
                    help="agent label for provenance (default: regina)")
    ap.add_argument("--limit", type=int, default=None, help="max memories to sync")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--llm", action="store_true",
                    help="v2: LLM extraction (per-memory entities + cross-entity relations)")
    ap.add_argument("--llm-url", default=os.environ.get("LLM_BASE_URL", DEFAULT_LLM_BASE_URL),
                    help="OpenAI-compatible base URL for extraction (default: local scheduler)")
    ap.add_argument("--llm-model", default=os.environ.get("LLM_MODEL", DEFAULT_LLM_MODEL),
                    help="model name for extraction (default: Qwen3.8-Flash-Next)")
    ap.add_argument("--llm-batch", type=int, default=LLM_BATCH_SIZE,
                    help="memories per LLM call (default: 10)")
    ap.add_argument("--no-prune", action="store_true",
                    help="keep orphan Memory nodes (skip deletion of ids "
                         "no longer present in agentmemory)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    base_url = os.environ.get("AGENTMEMORY_URL", DEFAULT_AGENTMEMORY_URL)
    neo4j_uri = os.environ.get("NEO4J_URI", DEFAULT_NEO4J_URI)
    neo4j_user = os.environ.get("NEO4J_USERNAME", "neo4j")
    if args.dry_run:
        # Dry-run still reads the graph for the prune report; fall back to
        # a dummy password (prune report silently skipped) if .env unreadable.
        try:
            password = load_neo4j_password()
        except SystemExit:
            password = "dry-run"
    else:
        password = load_neo4j_password()

    stats = sync(base_url, neo4j_uri, neo4j_user, password,
                 args.agent, args.limit, args.dry_run, args.verbose,
                 use_llm=args.llm, llm_url=args.llm_url,
                 llm_model=args.llm_model, llm_batch=args.llm_batch,
                 prune=not args.no_prune)
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
