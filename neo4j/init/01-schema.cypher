// ============================================================
// Neo4j Schema Initialization — Constraints & Indexes
// Loaded via /docker-entrypoint-initdb.d on first startup
// ============================================================

// --- Unique Constraints ---

CREATE CONSTRAINT agent_unique IF NOT EXISTS
FOR (a:Agent) REQUIRE a.id IS UNIQUE;

CREATE CONSTRAINT memory_unique IF NOT EXISTS
FOR (m:Memory) REQUIRE m.id IS UNIQUE;

CREATE CONSTRAINT entity_unique IF NOT EXISTS
FOR (e:Entity) REQUIRE e.name IS UNIQUE;

// --- Vector Index for Semantic Search ---
// 768 dimensions (default BERT/xenova embedding size), cosine similarity
CREATE VECTOR INDEX memory_embedding IF NOT EXISTS
FOR (m:Memory) ON m.embedding
OPTIONS {indexConfig: {
  `vector.dimensions`: 768,
  `vector.similarity_function`: 'cosine'
}};

// --- Temporal & Lookup Indexes ---

CREATE INDEX memory_timestamp IF NOT EXISTS
FOR (m:Memory) ON (m.timestamp);

CREATE INDEX memory_user IF NOT EXISTS
FOR (m:Memory) ON (m.user_id);

CREATE INDEX entity_user IF NOT EXISTS
FOR (e:Entity) ON (e.user_id);

CREATE INDEX entity_last_seen IF NOT EXISTS
FOR (e:Entity) ON (e.last_seen);

CREATE INDEX entity_type IF NOT EXISTS
FOR (e:Entity) ON (e.type);