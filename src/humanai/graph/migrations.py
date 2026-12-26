"""Ordered, idempotent schema migrations for the canonical Neo4j graph (SPEC 4).

Each migration runs once and is recorded as a `:SchemaMigration` node; every statement also uses
`IF NOT EXISTS`/`MERGE`, so a crash mid-migration is safe to re-run. A step may also be a function of the session
(a data backfill); it must be safe to re-run the same way.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable

from neo4j import Driver, Session

from humanai.contracts import norm_name

BACKFILL_BATCH = 1000  # memory nodes per backfill transaction

def entity_key(namespace: str, name: str) -> str:
    """An entity's unique key. A hash (WP-33): an index page keeps the bytes of keys removed from it."""
    return hashlib.sha256(f"{namespace}\x1f{name}".encode()).hexdigest()


def _backfill_names(s: Session) -> None:
    """WP-24: normal-form subject/predicate on memories written before migration 4 (only those still lacking it)."""
    while rows := s.run("MATCH (m:Memory) WHERE m.a_predicate IS NOT NULL AND m.a_predicate_norm IS NULL "
                        "RETURN m.id AS id, m.a_subject AS s, m.a_predicate AS p LIMIT $n", n=BACKFILL_BATCH).data():
        s.run("UNWIND $rows AS r MATCH (m:Memory {id: r.id}) SET m.a_subject_norm = r.s, m.a_predicate_norm = r.p",
              rows=[{"id": r["id"], "s": norm_name(r["s"]), "p": norm_name(r["p"])} for r in rows]).consume()


def _hash_entity_keys(s: Session) -> None:
    """WP-33: entity keys written before migration 5 held the name itself. A hash is 64 hex digits; a key that still
    holds a name has the separator."""
    while rows := s.run("MATCH (e:Entity) WHERE e.key CONTAINS '\x1f' RETURN e.key AS old, e.namespace AS ns, "
                        "e.name AS name LIMIT $n", n=BACKFILL_BATCH).data():
        s.run("UNWIND $rows AS r MATCH (e:Entity {key: r.old}) SET e.key = r.key",
              rows=[{"old": r["old"], "key": entity_key(r["ns"], r["name"])} for r in rows]).consume()


MIGRATIONS: list[tuple[int, str, list[str | Callable[[Session], None]]]] = [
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
    (4, "name normal forms and entity aliases (WP-24)", [
        "CREATE INDEX memory_predicate_norm IF NOT EXISTS FOR (n:Memory) ON (n.namespace, n.a_predicate_norm)",
        "CREATE INDEX memory_subject_norm IF NOT EXISTS FOR (n:Memory) ON (n.namespace, n.a_subject_norm)",
        "CREATE CONSTRAINT entity_alias_id IF NOT EXISTS FOR (n:EntityAlias) REQUIRE n.id IS UNIQUE",
        "CREATE INDEX entity_alias_lookup IF NOT EXISTS FOR (n:EntityAlias) ON (n.namespace, n.scope, n.lifecycle)",
        _backfill_names,
    ]),
    (5, "entity keys without the name (WP-33)", [
        _hash_entity_keys,
        "DROP CONSTRAINT entity_key IF EXISTS",  # built again below: its pages still hold the old keys
        "CREATE CONSTRAINT entity_key IF NOT EXISTS FOR (n:Entity) REQUIRE n.key IS UNIQUE",
    ]),
]
LATEST = MIGRATIONS[-1][0]
_NAME = re.compile(r"^CREATE (CONSTRAINT|INDEX|FULLTEXT INDEX) (\w+) ")
EXPECTED_CONSTRAINTS = {"schema_migration_version"} | {
    m[2] for _, _, qs in MIGRATIONS for q in qs if isinstance(q, str) and (m := _NAME.match(q)) and m[1] == "CONSTRAINT"}
# indexes over text of a memory; `GraphStore.scrub` builds them again, because they keep what was deleted (WP-33)
TEXT_INDEXES = {name: q for _, _, qs in MIGRATIONS for q in qs if isinstance(q, str) and (m := _NAME.match(q))
                and (name := m[2]) in ("memory_content", "memory_assertion_key", "memory_predicate_norm",
                                       "memory_subject_norm")}
EXPECTED_INDEXES = {m[2] for _, _, qs in MIGRATIONS for q in qs
                    if isinstance(q, str) and (m := _NAME.match(q)) and m[1] != "CONSTRAINT"}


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
                q(s) if callable(q) else s.run(q).consume()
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
