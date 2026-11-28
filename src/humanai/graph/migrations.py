"""Ordered, idempotent schema migrations for the canonical Neo4j graph (SPEC 4).

Each migration runs once and is recorded as a `:SchemaMigration` node; every statement also uses
`IF NOT EXISTS`/`MERGE`, so a crash mid-migration is safe to re-run.
"""
from __future__ import annotations

import re

from neo4j import Driver

MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (1, "core constraints, indexes and outbox counter", [
        "CREATE CONSTRAINT memory_id IF NOT EXISTS FOR (n:Memory) REQUIRE n.id IS UNIQUE",
        "CREATE CONSTRAINT goal_id IF NOT EXISTS FOR (n:Goal) REQUIRE n.id IS UNIQUE",
        "CREATE CONSTRAINT event_id IF NOT EXISTS FOR (n:Event) REQUIRE n.id IS UNIQUE",
        "CREATE CONSTRAINT entity_key IF NOT EXISTS FOR (n:Entity) REQUIRE n.key IS UNIQUE",
        "CREATE CONSTRAINT tombstone_id IF NOT EXISTS FOR (n:Tombstone) REQUIRE n.id IS UNIQUE",
        "CREATE CONSTRAINT idempotency_key IF NOT EXISTS FOR (n:IdempotencyKey) REQUIRE n.scoped_key IS UNIQUE",
        "CREATE CONSTRAINT outbox_seq IF NOT EXISTS FOR (n:Outbox) REQUIRE n.seq IS UNIQUE",
        "CREATE CONSTRAINT outbox_event_id IF NOT EXISTS FOR (n:Outbox) REQUIRE n.event_id IS UNIQUE",
        "CREATE CONSTRAINT outbox_counter_id IF NOT EXISTS FOR (n:OutboxCounter) REQUIRE n.id IS UNIQUE",
        "CREATE INDEX memory_ns_scope IF NOT EXISTS FOR (n:Memory) ON (n.namespace, n.scope)",
        "CREATE INDEX memory_kind IF NOT EXISTS FOR (n:Memory) ON (n.kind)",
        "CREATE INDEX memory_lifecycle IF NOT EXISTS FOR (n:Memory) ON (n.lifecycle)",
        "CREATE INDEX goal_ns IF NOT EXISTS FOR (n:Goal) ON (n.namespace)",
        "CREATE INDEX event_ns IF NOT EXISTS FOR (n:Event) ON (n.namespace)",
        "CREATE INDEX outbox_pending IF NOT EXISTS FOR (n:Outbox) ON (n.acked, n.seq)",
        "MERGE (c:OutboxCounter {id: 1}) ON CREATE SET c.seq = 0",
    ]),
    (2, "assertion-key lookup for belief revision (WP-05)", [
        "CREATE INDEX memory_assertion_key IF NOT EXISTS FOR (n:Memory) ON (n.namespace, n.a_subject, n.a_predicate)",
    ]),
    (3, "full-text index for lexical retrieval (WP-06)", [
        "CREATE FULLTEXT INDEX memory_content IF NOT EXISTS FOR (n:Memory) ON EACH [n.content] "
        "OPTIONS {indexConfig: {`fulltext.analyzer`: 'english'}}",
        "CREATE INDEX goal_ns_scope IF NOT EXISTS FOR (n:Goal) ON (n.namespace, n.scope)",
    ]),
]
LATEST = MIGRATIONS[-1][0]
_NAME = re.compile(r"^CREATE (CONSTRAINT|INDEX|FULLTEXT INDEX) (\w+) ")
EXPECTED_CONSTRAINTS = {"schema_migration_version"} | {
    m[2] for _, _, qs in MIGRATIONS for q in qs if (m := _NAME.match(q)) and m[1] == "CONSTRAINT"}
EXPECTED_INDEXES = {m[2] for _, _, qs in MIGRATIONS for q in qs if (m := _NAME.match(q)) and m[1] != "CONSTRAINT"}


def migrate(driver: Driver, database: str) -> list[int]:
    """Apply pending migrations; returns the versions applied by this call (empty when current)."""
    with driver.session(database=database) as s:
        s.run("CREATE CONSTRAINT schema_migration_version IF NOT EXISTS "
              "FOR (n:SchemaMigration) REQUIRE n.version IS UNIQUE").consume()
        done = {r["v"] for r in s.run("MATCH (n:SchemaMigration) RETURN n.version AS v")}
        applied = []
        for version, description, statements in MIGRATIONS:
            if version in done:
                continue
            for q in statements:
                s.run(q).consume()
            s.run("MERGE (n:SchemaMigration {version: $v}) ON CREATE SET n.description = $d, n.applied_at = datetime()",
                  v=version, d=description).consume()
            applied.append(version)
        return applied


def schema_report(driver: Driver, database: str) -> tuple[int | None, set[str], set[str]]:
    """(highest applied version, missing constraint names, missing index names)."""
    with driver.session(database=database) as s:
        v = s.run("MATCH (n:SchemaMigration) RETURN max(n.version) AS v").single()["v"]
        cons = {r["name"] for r in s.run("SHOW CONSTRAINTS YIELD name")}
        idx = {r["name"] for r in s.run("SHOW INDEXES YIELD name")}
    return v, EXPECTED_CONSTRAINTS - cons, EXPECTED_INDEXES - idx
