// ============================================================
// Neo4j Domain Labels — Entity Type Declarations
// Run after 01-schema.cypher to pre-declare common entity types
// These are applied dynamically during sync but declared here
// for documentation and early validation
// ============================================================

// --- Common Entity Labels ---
// These represent the types of entities the sync service will
// extract from agentmemory and upsert into the graph.

// Project & Infrastructure
// :Project, :Service, :Repository, :Branch, :Commit
// :DockerVolume, :DockerNetwork, :Container

// Technology & Tools
// :Technology, :Framework, :Library, :API, :Protocol
// :Tool, :Plugin, :Configuration

// People & Organizations
// :Person, :Organization, :Team, :Role

// Tasks & Documentation
// :Ticket, :Issue, :PRD, :ADR, :Decision
// :Meeting, :Note, :Specification

// Hardware & Infrastructure
// :GPU, :Server, :Database, :Cache, :LoadBalancer

// --- Relationship Types ---
// These are the structural relationships the sync service creates:
//
// (a:Entity)-[:DEPENDS_ON]->(b:Entity)
// (a:Entity)-[:PART_OF]->(b:Project)
// (a:Entity)-[:USES]->(b:Technology)
// (a:Entity)-[:CONNECTS_TO]->(b:Service)
// (a:Entity)-[:BLOCKS]->(b:Ticket)
// (a:Entity)-[:RELATED_TO {type: String}]->(b:Entity)
// (a:Person)-[:CONTRIBUTED_TO]->(b:Project)
// (a:Service)-[:RUNS_ON]->(b:Server)
// (a:Library)-[:COMPATIBLE_WITH]->(b:Framework)

// --- Sample Seed Data (optional — remove in production) ---
// Uncomment below to populate initial reference nodes:

/*
MERGE (p:Project {name: 'ai-stack'})
SET p.description = 'Docker Compose orchestration hub for local AI infrastructure',
    p.created = datetime();

MERGE (s:Service {name: 'llama-scheduler'})
MERGE (s)-[:PART_OF]->(p);

MERGE (s2:Service {name: 'open-webui'})
MERGE (s2)-[:PART_OF]->(p);

MERGE (t:Technology {name: 'Docker'})
MERGE (p)-[:USES]->(t);
*/