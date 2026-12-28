"""Canonical graph store (SPEC 4): Neo4j repositories with transactional outbox, optimistic versions,
idempotency keys, namespace/scope filtering and content-free deletion tombstones.

Every write runs in ONE transaction that changes the canonical node(s), appends a content-free
`:Outbox` event (record id + version + op) and, when a key is given, stores the idempotency result.
Neo4j being unreachable raises `GraphUnavailable`; nothing is ever acknowledged without a commit.
This is the low-level repository: callers outside `capture` (WP-05) must not write memory directly.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from neo4j import Driver, GraphDatabase, ManagedTransaction
from neo4j.exceptions import ClientError, ConstraintError, ServiceUnavailable, SessionExpired

from humanai.contracts import (Access, EntityAlias, Goal, Lifecycle, MemoryKind, MemoryRecord, Revision, Scope,
                               norm_name)
from humanai.lifecycle import neo4j as neo4j_proc
from humanai.lifecycle import secrets
from humanai.settings import Layout, Settings

from .migrations import TEXT_INDEXES, entity_key, migrate

_UNAVAILABLE = (ServiceUnavailable, SessionExpired, OSError)

# Psychological kinds are views over one :Memory model; the second label follows SPEC 4's suggestions.
KIND_LABEL = {
    MemoryKind.working: "WorkingState",
    MemoryKind.episodic: "Episode",
    MemoryKind.semantic: "Assertion",
    MemoryKind.procedural: "Procedure",
    MemoryKind.prospective: "Commitment",
    MemoryKind.relationship: "Assertion",
    MemoryKind.autobiographical: "NarrativeChapter",
    MemoryKind.self_model: "SelfModelSnapshot",
}


class GraphError(Exception):
    pass


class GraphUnavailable(GraphError):
    """Neo4j unreachable: maps to the `unavailable` error code. Nothing was written."""


class NotFound(GraphError):
    """Absent, or outside the caller's namespace/scope (indistinguishable on purpose)."""


class VersionConflict(GraphError):
    def __init__(self, record_id: str, current_version: int):
        super().__init__(f"{record_id}: current version is {current_version}")
        self.record_id, self.current_version = record_id, current_version


class Resurrection(GraphError):
    """The id belongs to a deleted record (tombstone); it can never be written again."""


class InvalidWrite(GraphError):
    pass


class SourceUnavailable(GraphError):
    """WP-20: the source event's text expired, was scrubbed or changed, so nothing derived from it is written."""


class Protected(GraphError):
    """A retention action was refused at commit time: the item is protected now (SPEC 5.1)."""
    def __init__(self, record_id: str, rules: list[str]):
        super().__init__(f"{record_id}: protected ({', '.join(rules)})")
        self.record_id, self.rules = record_id, rules


OPEN_GOALS = ("proposed", "active", "blocked", "paused")
STALE_TAG = "stale"  # derived record whose source was corrected/deleted: lifecycle candidate until revalidated


@dataclass(frozen=True)
class WriteResult:
    record_id: str
    version: int
    outbox_seq: int | None  # None for writes that need no projection (source events)
    replayed: bool = False


@dataclass(frozen=True)
class OutboxEvent:
    seq: int
    event_id: str
    record_type: str  # memory | goal
    record_id: str
    version: int
    op: str  # upsert | delete
    namespace: str
    created_at: str


# WP-33 `scrub`: nodes per transaction, and per node one long text (its own store) plus short ones (another store)
FILLER_BATCH = 128
TEXT_BLOCK = 120  # bytes of text in one block of Neo4j's text store
FILLER_TEXT = 68 * TEXT_BLOCK  # whole blocks: what a last, half-filled one covers would stay readable (WP-34)
FILLER_GROWTH = 8 * FILLER_TEXT  # a scrub fills more than once; writes by others go on in between
REWRITE_BATCH = 500  # records written again per transaction
FILLER_SHORT = 24
FILLER_SHORTS = 8
TEXT_INDEX_WAIT_SECONDS = 60


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _memory_props(r: MemoryRecord) -> dict[str, Any]:
    return {"id": str(r.id), "namespace": r.namespace, "scope": r.scope.value, "kind": r.kind.value,
            "lifecycle": r.lifecycle.value, "record_version": r.record_version,
            "content_version": r.indexing.content_version, "content": r.content,
            "event_time": r.event_time.isoformat(), "recorded_time": r.recorded_time.isoformat(),
            "attribution_mode": r.attribution.mode.value, "about": r.attribution.about,
            "a_subject": r.assertion.subject if r.assertion else None,
            "a_predicate": r.assertion.predicate if r.assertion else None,
            "a_qualifier": r.assertion.qualifier if r.assertion else None,
            "a_subject_norm": norm_name(r.assertion.subject) if r.assertion else None,  # WP-24: compared by these
            "a_predicate_norm": norm_name(r.assertion.predicate) if r.assertion else None,
            "pinned": r.retention.protected,
            "doc": r.model_dump_json()}


_OPEN = [Lifecycle.active.value, Lifecycle.disputed.value, Lifecycle.candidate.value]


def _alias_props(a: EntityAlias) -> dict[str, Any]:
    return {"id": str(a.id), "namespace": a.namespace, "scope": a.scope.value, "alias": a.alias,
            "canonical": a.canonical, "version": a.version, "lifecycle": a.lifecycle,
            "created_at": a.created_at.isoformat(), "doc": a.model_dump_json()}


def _prior(r: MemoryRecord) -> dict[str, Any]:
    """WP-24: the part of a record an alias may change, as it was before; unmerge puts it back."""
    return {"lifecycle": r.lifecycle.value, "revision": r.revision.model_dump(mode="json"),
            "valid_to": r.valid_to.isoformat() if r.valid_to else None}


def _in_window(var: str) -> str:
    """Cypher clause (after a WHERE) keeping `var` inside the $start/$end event-time window; nulls are open ends."""
    return (f"AND ($start IS NULL OR datetime({var}.event_time) >= datetime($start)) "
            f"AND ($end IS NULL OR datetime({var}.event_time) <= datetime($end)) ")


def _window(time_range: tuple | None) -> dict[str, str | None]:
    start, end = time_range or (None, None)
    return {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None}


def _goal_props(g: Goal) -> dict[str, Any]:
    return {"id": str(g.id), "namespace": g.namespace, "scope": g.scope.value, "status": g.status.value,
            "version": g.version, "priority": g.priority, "doc": g.model_dump_json()}


def _valid[M: (MemoryRecord, Goal)](m: M) -> M:
    """Re-validate: `model_copy(update=...)` skips validation, and only valid records may be stored."""
    return type(m).model_validate(m.model_dump())


def _ids(xs) -> list[str]:
    return [str(x) for x in xs]


class GraphStore:
    def __init__(self, driver: Driver, database: str, stale_depth: int = 1):
        self.driver, self.database = driver, database
        self.stale_depth = stale_depth  # open() passes retention.stale_max_depth
        self._text_index_ready, self._text_index_builds = threading.Event(), 0  # WP-33 `scrub`
        self._text_index_ready.set()

    @classmethod
    def open(cls, s: Settings, layout: Layout) -> GraphStore:
        """Connect with the app's credentials and bring the schema to the latest migration."""
        pw = secrets.read(layout.secrets_file).get(neo4j_proc.SECRET_KEY)
        if not pw:
            raise GraphUnavailable(f"no Neo4j password in {layout.secrets_file}; run `humanai install`")
        driver = GraphDatabase.driver(neo4j_proc.uri(s), auth=(s.neo4j.user, pw),
                                      connection_timeout=s.graph.connection_timeout_seconds,
                                      max_transaction_retry_time=s.graph.max_transaction_retry_seconds,
                                      # "label does not exist" on a young graph, and the pinned-version
                                      # deprecation of fulltext.queryNodes (status.md R5): stderr noise only
                                      notifications_disabled_classifications=["UNRECOGNIZED", "DEPRECATION"])
        store = cls(driver, s.neo4j.database, s.retention.stale_max_depth)
        try:
            driver.verify_connectivity()
            store.applied_migrations = migrate(driver, s.neo4j.database)
        except _UNAVAILABLE as e:
            driver.close()
            raise GraphUnavailable(f"Neo4j unreachable at {neo4j_proc.uri(s)}: {e}") from None
        except Exception:
            driver.close()
            raise
        return store

    def close(self) -> None:
        self.driver.close()

    def __enter__(self) -> GraphStore:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- transaction plumbing ----------

    def _tx(self, fn: Callable[[ManagedTransaction], Any], write: bool) -> Any:
        try:
            with self.driver.session(database=self.database) as s:
                return (s.execute_write if write else s.execute_read)(fn)
        except _UNAVAILABLE as e:
            raise GraphUnavailable(f"Neo4j unavailable; nothing was {'written' if write else 'read'}: {e}") from None

    def _write(self, namespace: str, key: str | None,
               op: Callable[[ManagedTransaction], tuple[str, str, int, str | None]]) -> WriteResult:
        """Run `op` (returns record_type, record_id, version, outbox op or None) + outbox + key in one tx."""
        scoped = f"{namespace}\x1f{key}" if key else None

        def replay(tx: ManagedTransaction) -> WriteResult | None:
            r = tx.run("MATCH (k:IdempotencyKey {scoped_key: $k}) RETURN k.result AS r", k=scoped).single()
            return WriteResult(**json.loads(r["r"]), replayed=True) if r else None

        def work(tx: ManagedTransaction) -> WriteResult:
            if scoped and (prior := replay(tx)):
                return prior
            res = op(tx)
            items = res if isinstance(res, list) else [res]  # first item is the primary result
            seqs = [self._append_outbox(tx, namespace, *it) for it in items if it[3]]
            result = WriteResult(items[0][1], items[0][2], seqs[0] if seqs else None)
            if scoped:
                tx.run("CREATE (:IdempotencyKey {scoped_key: $k, namespace: $ns, result: $r, created_at: $t})",
                       k=scoped, ns=namespace, t=_now(),
                       r=json.dumps({k: v for k, v in asdict(result).items() if k != "replayed"})).consume()
            return result

        try:
            return self._tx(work, write=True)
        except ConstraintError as e:
            # a concurrent writer with the same key committed first: return its result
            if scoped and (prior := self._tx(replay, write=False)):
                return prior
            raise GraphError(f"constraint violated, transaction rolled back: {e.message}") from None
        except VersionConflict:
            # same key and same record id, committed between our key check and our existence check (read
            # committed): that write is this one (decisions.md #40)
            if scoped and (prior := self._tx(replay, write=False)):
                return prior
            raise

    @staticmethod
    def _append_outbox(tx: ManagedTransaction, namespace: str, record_type: str, record_id: str, version: int,
                       op: str) -> int:
        # lock-then-read: the counter is read only after this tx holds its write lock (no lost update)
        tx.run("MATCH (c:OutboxCounter {id: 1}) SET c._lock = true").consume()
        seq = tx.run("MATCH (c:OutboxCounter {id: 1}) SET c.seq = c.seq + 1 RETURN c.seq AS s").single()["s"]
        tx.run("CREATE (:Outbox {seq: $seq, event_id: $eid, record_type: $rt, record_id: $rid, version: $v,"
               " op: $op, namespace: $ns, created_at: $t, acked: false})",
               seq=seq, eid=str(uuid.uuid4()), rt=record_type, rid=record_id, v=version, op=op,
               ns=namespace, t=_now()).consume()
        return seq

    @staticmethod
    def _lock_version(tx: ManagedTransaction, label: str, vprop: str, rid: str, namespace: str) -> dict:
        """Take the node's write lock, then read its committed version (no lost updates)."""
        if not tx.run(f"MATCH (n:{label} {{id: $id, namespace: $ns}}) SET n._lock = true RETURN n.id",
                      id=rid, ns=namespace).single():
            raise NotFound(rid)
        return tx.run(f"MATCH (n:{label} {{id: $id}}) RETURN n.{vprop} AS v, n.kind AS kind", id=rid).single().data()

    @staticmethod
    def _tombstoned(tx: ManagedTransaction, rid: str) -> bool:
        return tx.run("MATCH (t:Tombstone {id: $id}) RETURN t.id", id=rid).single() is not None

    # ---------- memory ----------

    def create_memory(self, rec: MemoryRecord, idempotency_key: str | None = None,
                      source_sha256: str | None = None) -> WriteResult:
        """`source_sha256` (WP-20): the source events must still hold exactly that text when this commits. The event
        lock serializes with `expire_event`, so an expiry racing an approval either runs first (refused here) or
        after (the memory keeps provenance, as for any retained memory)."""
        rec = _valid(rec)
        if rec.record_version != 1:
            raise InvalidWrite("a new record starts at record_version 1")
        rid = str(rec.id)

        def op(tx):
            if self._tombstoned(tx, rid):
                raise Resurrection(rid)
            if cur := tx.run("MATCH (m:Memory {id: $id}) RETURN m.record_version AS v", id=rid).single():
                raise VersionConflict(rid, cur["v"])
            self._require_source(tx, rec, source_sha256)
            tx.run("CREATE (m:Memory) SET m = $p, m:$($label)", p=_memory_props(rec), label=KIND_LABEL[rec.kind]).consume()
            self._link_memory(tx, rec)
            return "memory", rid, 1, "upsert"
        return self._write(rec.namespace, idempotency_key, op)

    @staticmethod
    def _require_source(tx, rec: MemoryRecord, source_sha256: str | None) -> None:
        for eid in ([] if source_sha256 is None else _ids(rec.provenance.source_event_ids)):
            row = tx.run("MATCH (e:Event {id: $id, namespace: $ns}) SET e._lock = true RETURN e.content AS c",
                         id=eid, ns=rec.namespace).single()
            if row is None or row["c"] is None or hashlib.sha256(row["c"].encode()).hexdigest() != source_sha256:
                raise SourceUnavailable(f"{eid}: the source text expired, was deleted or changed; nothing written")

    def commit_memories(self, namespace: str, creates: list[MemoryRecord],
                        updates: list[tuple[MemoryRecord, int]], idempotency_key: str | None = None,
                        source_sha256: str | None = None, alias: EntityAlias | None = None,
                        via: Collection[tuple[str, Collection[str], dict | None]] = ()) -> WriteResult:
        """Create and update several records in ONE transaction (supersession, disputes).

        `updates` are (record, expected_version); each becomes expected_version + 1 or the whole
        transaction fails with VersionConflict. Primary result: first create, else first update.
        `source_sha256` guards each create as in `create_memory` (WP-23: an approved candidate that disputes or
        supersedes a belief).
        WP-24: `alias` is created first in the same transaction (a merge; then it is the primary result). `via` lists
        (memory id, alias ids, prior state) for records whose change crosses two merged names: each gets a VIA_ALIAS
        link holding its state from before the first such change (an update's is read here when `prior` is None)
        and the version it has now, so an unmerge can restore it.
        """
        creates = [_valid(r) for r in creates]
        updates = [(_valid(r), v) for r, v in updates]
        if any(r.namespace != namespace for r in creates + [u for u, _ in updates]):
            raise InvalidWrite("all records must be in the transaction's namespace")

        via_ids = {str(m) for m, _, _ in via}

        def op(tx):
            out, priors = [], {}
            if alias is not None:
                self._create_alias(tx, alias)
            for rec, expected in updates:
                rid = str(rec.id)
                if self._tombstoned(tx, rid):
                    raise NotFound(rid)
                cur = self._lock_version(tx, "Memory", "record_version", rid, namespace)
                if cur["v"] != expected:
                    raise VersionConflict(rid, cur["v"])
                if rid in via_ids:
                    priors[rid] = _prior(self._doc(tx, rid))
                new = rec.model_copy(update={"record_version": cur["v"] + 1})
                tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=rid, p=_memory_props(new)).consume()
                out.append(("memory", rid, new.record_version, "upsert", new))
            for rec in creates:
                rid = str(rec.id)
                if rec.record_version != 1:
                    raise InvalidWrite("a new record starts at record_version 1")
                if self._tombstoned(tx, rid):
                    raise Resurrection(rid)
                if cur := tx.run("MATCH (m:Memory {id: $id}) RETURN m.record_version AS v", id=rid).single():
                    raise VersionConflict(rid, cur["v"])
                self._require_source(tx, rec, source_sha256)
                tx.run("CREATE (m:Memory) SET m = $p, m:$($label)", p=_memory_props(rec),
                       label=KIND_LABEL[rec.kind]).consume()
                out.append(("memory", rid, 1, "upsert", rec))
            for *_, rec in out:  # link after all nodes exist, so new<->old relations resolve
                self._link_memory(tx, rec)
            out = out[len(updates):] + out[:len(updates)] if creates else out
            corrected = [str(r.id) for r, _ in updates
                         if r.lifecycle == Lifecycle.superseded and r.revision.kind == "correction"]
            stale = self._mark_stale(tx, namespace, corrected, "corrected", {o[1] for o in out}) if corrected else []
            closed = [str(r.id) for r, _ in updates if r.lifecycle == Lifecycle.superseded]
            written = {o[1] for o in out + stale}
            settled = self._settle(tx, self._disputed_with(tx, namespace, closed), written) if closed else []
            for mid, alias_ids, prior in via:
                self._link_via(tx, str(mid), alias_ids, prior if prior is not None else priors[str(mid)])
            head = [("entity_alias", str(alias.id), alias.version, None)] if alias is not None else []
            return head + [o[:4] for o in out] + stale + settled
        return self._write(namespace, idempotency_key, op)

    @staticmethod
    def _doc(tx: ManagedTransaction, rid: str) -> MemoryRecord:
        return MemoryRecord.model_validate_json(tx.run("MATCH (m:Memory {id: $id}) RETURN m.doc AS d", id=rid).single()["d"])

    @staticmethod
    def _create_alias(tx: ManagedTransaction, a: EntityAlias) -> None:
        """One hop, one active alias per name (the capture service checks first; this holds under any caller)."""
        a = _valid(a)
        if tx.run("MATCH (x:EntityAlias {namespace: $ns, scope: $sc, lifecycle: 'active'}) "
                  "WHERE x.alias IN [$a, $c] OR x.canonical = $a RETURN x.id LIMIT 1",
                  ns=a.namespace, sc=a.scope.value, a=a.alias, c=a.canonical).single():
            raise InvalidWrite(f"{a.alias!r} or {a.canonical!r} is already in an active merge that this one would chain")
        tx.run("CREATE (x:EntityAlias) SET x = $p", p=_alias_props(a)).consume()

    @staticmethod
    def _link_via(tx: ManagedTransaction, mid: str, alias_ids: Collection[str], prior: dict) -> None:
        tx.run("MATCH (m:Memory {id: $m}) UNWIND $aids AS aid MATCH (a:EntityAlias {id: aid, namespace: m.namespace}) "
               "MERGE (m)-[v:VIA_ALIAS]->(a) ON CREATE SET v.prior = $prior SET v.record_version = m.record_version",
               m=mid, aids=_ids(alias_ids), prior=json.dumps(prior)).consume()

    # ---------- entity aliases (WP-24) ----------

    def aliases(self, namespace: str, scope: Scope | None = None, active_only: bool = True) -> list[EntityAlias]:
        rows = self._tx(lambda tx: tx.run(
            "MATCH (a:EntityAlias {namespace: $ns}) WHERE ($sc IS NULL OR a.scope = $sc) "
            "AND (NOT $active OR a.lifecycle = 'active') RETURN a.doc AS d ORDER BY a.created_at, a.id",
            ns=namespace, sc=Scope(scope).value if scope else None, active=active_only).data(), write=False)
        return [EntityAlias.model_validate_json(r["d"]) for r in rows]

    def get_alias(self, namespace: str, alias_id: str) -> EntityAlias | None:
        r = self._tx(lambda tx: tx.run("MATCH (a:EntityAlias {id: $id, namespace: $ns}) RETURN a.doc AS d",
                                       id=str(alias_id), ns=namespace).single(), write=False)
        return EntityAlias.model_validate_json(r["d"]) if r else None

    def alias_links(self, namespace: str, alias_id: str) -> list[dict]:
        """Records an alias changed: their current version and the version the alias left them at."""
        return self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {namespace: $ns})-[v:VIA_ALIAS]->(:EntityAlias {id: $id}) "
            "RETURN m.id AS memory_id, m.record_version AS current, v.record_version AS linked ORDER BY m.id",
            ns=namespace, id=str(alias_id)).data(), write=False)

    def revoke_alias(self, namespace: str, alias_id: str,
                     idempotency_key: str | None = None) -> tuple[WriteResult, list[str], list[str]]:
        """WP-24 unmerge in ONE transaction: the alias becomes `revoked` (a new version), and each record linked to it
        that is still at the linked version gets a new version with its state from before the alias. A record changed
        since is returned in `changed` and left alone (history keeps every step). Returns (result, restored, changed);
        a replayed key returns empty lists."""
        restored: list[str] = []
        changed: list[str] = []

        def op(tx):
            restored.clear()
            changed.clear()
            row = tx.run("MATCH (a:EntityAlias {id: $id, namespace: $ns}) SET a._lock = true RETURN a.doc AS d",
                         id=str(alias_id), ns=namespace).single()
            if row is None:
                raise NotFound(str(alias_id))
            a = EntityAlias.model_validate_json(row["d"])
            if a.lifecycle != "active":
                raise InvalidWrite(f"alias {alias_id} is already revoked")
            out, recs = [], []
            for r in tx.run("MATCH (m:Memory {namespace: $ns})-[v:VIA_ALIAS]->(:EntityAlias {id: $id}) "
                            "RETURN m.id AS id, v.record_version AS linked, v.prior AS prior ORDER BY m.id",
                            ns=namespace, id=str(alias_id)).data():
                cur = self._lock_version(tx, "Memory", "record_version", r["id"], namespace)
                if cur["v"] != r["linked"]:
                    changed.append(r["id"])
                    continue
                p = json.loads(r["prior"])
                new = _valid(self._doc(tx, r["id"]).model_copy(update={
                    "lifecycle": Lifecycle(p["lifecycle"]), "revision": Revision.model_validate(p["revision"]),
                    "valid_to": datetime.fromisoformat(p["valid_to"]) if p["valid_to"] else None,
                    "record_version": cur["v"] + 1}))
                tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=r["id"], p=_memory_props(new)).consume()
                recs.append(new)
                out.append(("memory", r["id"], new.record_version, "upsert"))
                restored.append(r["id"])
            for rec in recs:
                self._link_memory(tx, rec)
            rev = _valid(a.model_copy(update={"lifecycle": "revoked", "version": a.version + 1,
                                              "revoked_at": datetime.now(timezone.utc)}))
            tx.run("MATCH (x:EntityAlias {id: $id}) SET x += $p", id=str(alias_id), p=_alias_props(rev)).consume()
            return [("entity_alias", str(alias_id), rev.version, None), *out]
        w = self._write(namespace, idempotency_key, op)
        return w, list(restored), list(changed)

    def find_by_key(self, namespace: str, scope: Scope, subject: str | Collection[str] | None,
                    predicate: str) -> list[MemoryRecord]:
        """Records sharing an assertion predicate (and subject, unless None) in one namespace/scope, any lifecycle.
        Names compare in `norm_name` form (WP-24); `subject` may be several names (a merge group)."""
        names = None if subject is None else [norm_name(x) for x in ([subject] if isinstance(subject, str) else subject)]
        rows = self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {namespace: $ns, scope: $sc, a_predicate_norm: $p}) "
            "WHERE $s IS NULL OR m.a_subject_norm IN $s RETURN m.doc AS doc",
            ns=namespace, sc=Scope(scope).value, s=names, p=norm_name(predicate)).data(), write=False)
        return [MemoryRecord.model_validate_json(r["doc"]) for r in rows]

    def subject_records(self, namespace: str, scope: Scope, names: Collection[str]) -> list[MemoryRecord]:
        """WP-24: open direct assertions whose subject is one of `names` (normal form), any predicate."""
        rows = self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {namespace: $ns, scope: $sc}) WHERE m.a_subject_norm IN $names "
            "AND m.attribution_mode = 'direct' AND m.lifecycle IN $open RETURN m.doc AS doc ORDER BY m.recorded_time, m.id",
            ns=namespace, sc=Scope(scope).value, names=[norm_name(x) for x in names], open=_OPEN).data(), write=False)
        return [MemoryRecord.model_validate_json(r["doc"]) for r in rows]

    def subject_names(self, namespace: str, scope: Scope, limit: int) -> list[dict]:
        """WP-24 suggestions: distinct normal-form subjects of open direct assertions with their counts, most recently
        recorded first."""
        rows = self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {namespace: $ns, scope: $sc}) WHERE m.a_subject_norm IS NOT NULL "
            "AND m.attribution_mode = 'direct' AND m.lifecycle IN $open "
            "WITH m.a_subject_norm AS name, count(m) AS n, max(m.recorded_time) AS t RETURN name, n ORDER BY t DESC LIMIT $lim",
            ns=namespace, sc=Scope(scope).value, open=_OPEN, lim=limit).data(), write=False)
        return [dict(r) for r in rows]

    def key_vocabulary(self, namespace: str, scope: Scope, limit: int) -> list[dict]:
        """WP-23: distinct (subject, predicate) names of open, direct assertions in one namespace/scope, most recently
        recorded first, each with the newest memory id carrying it. Names only: never values or content."""
        rows = self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {namespace: $ns, scope: $sc}) WHERE m.a_predicate IS NOT NULL "
            "AND m.attribution_mode = 'direct' AND m.lifecycle IN $open "
            "WITH m ORDER BY m.recorded_time DESC "
            "WITH m.a_subject AS subject, m.a_predicate AS predicate, collect(m.id)[0] AS id, "
            "max(m.recorded_time) AS t RETURN subject, predicate, id ORDER BY t DESC LIMIT $n",
            ns=namespace, sc=Scope(scope).value, n=limit,
            open=[Lifecycle.active.value, Lifecycle.disputed.value, Lifecycle.candidate.value]).data(), write=False)
        return [dict(r) for r in rows]

    def get_event(self, namespace: str, event_id: str) -> dict | None:
        r = self._tx(lambda tx: tx.run("MATCH (e:Event {id: $id, namespace: $ns}) RETURN properties(e) AS p",
                                       id=str(event_id), ns=namespace).single(), write=False)
        return dict(r["p"]) if r else None

    def update_memory(self, rec: MemoryRecord, expected_version: int,
                      idempotency_key: str | None = None) -> WriteResult:
        """Replace the record; stored version becomes expected_version + 1 (rec.record_version is ignored)."""
        rec = _valid(rec)
        rid = str(rec.id)

        def op(tx):
            if self._tombstoned(tx, rid):
                raise NotFound(rid)
            cur = self._lock_version(tx, "Memory", "record_version", rid, rec.namespace)
            if cur["v"] != expected_version:
                raise VersionConflict(rid, cur["v"])
            if cur["kind"] != rec.kind.value:
                raise InvalidWrite("kind cannot change; supersede with a new record instead")
            new = rec.model_copy(update={"record_version": cur["v"] + 1})
            tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=rid, p=_memory_props(new)).consume()
            self._link_memory(tx, new)
            return "memory", rid, new.record_version, "upsert"
        return self._write(rec.namespace, idempotency_key, op)

    def delete_memory(self, namespace: str, record_id: str, idempotency_key: str | None = None) -> WriteResult:
        """Remove the node and its relations; keep a content-free tombstone (id, kind, version, time)."""
        rid = str(record_id)

        def op(tx):
            cur = self._lock_version(tx, "Memory", "record_version", rid, namespace)
            stale = self._mark_stale(tx, namespace, [rid], "deleted", {rid})  # before the reverse links go
            others = self._disputed_with(tx, namespace, [rid])  # likewise
            # purge retained source text that no surviving memory still cites (SPEC 4 deletion)
            tx.run("MATCH (m:Memory {id: $id})-[:SUPPORTED_BY]->(e:Event) "
                   "WHERE NOT EXISTS { MATCH (o:Memory)-[:SUPPORTED_BY]->(e) WHERE o.id <> $id } "
                   "SET e.content = null, e.purged_at = $t", id=rid, t=_now()).consume()
            tx.run("MATCH (m:Memory {id: $id}) DETACH DELETE m", id=rid).consume()
            tx.run("CREATE (:Tombstone {id: $id, namespace: $ns, record_type: 'memory', kind: $kind,"
                   " last_version: $v, deleted_at: $t})", id=rid, ns=namespace, kind=cur["kind"], v=cur["v"],
                   t=_now()).consume()
            return ([("memory", rid, cur["v"] + 1, "delete")] + stale
                    + self._settle(tx, others, {rid} | {s[1] for s in stale}))
        return self._write(namespace, idempotency_key, op)

    @staticmethod
    def _disputed_with(tx: ManagedTransaction, namespace: str, ids: list[str]) -> list[str]:
        """Disputed records in a contradiction with any of `ids`, in either direction."""
        return [r["id"] for r in tx.run(
            "UNWIND $ids AS i MATCH (:Memory {id: i, namespace: $ns})-[:CONTRADICTS]-(o:Memory {lifecycle: 'disputed'}) "
            "RETURN DISTINCT o.id AS id ORDER BY id", ids=ids, ns=namespace).data()]

    @staticmethod
    def _settle(tx: ManagedTransaction, ids: list[str], skip: set[str]) -> list[tuple]:
        """WP-32: a disputed record becomes active again in the SAME transaction that closed (superseded or deleted)
        its last open contradiction. `revision.contradicts` stays: it is the history of the dispute."""
        items = []
        for r in tx.run("UNWIND $ids AS i MATCH (m:Memory {id: i, lifecycle: 'disputed'}) WHERE NOT m.id IN $skip "
                        "AND NOT EXISTS { MATCH (m)-[:CONTRADICTS]-(o:Memory) "
                        "  WHERE o.lifecycle IN ['active', 'disputed', 'candidate'] } "
                        "SET m._lock = true RETURN m.id AS id, m.doc AS doc, m.record_version AS v",
                        ids=ids, skip=list(skip)).data():
            new = _valid(MemoryRecord.model_validate_json(r["doc"]).model_copy(
                update={"lifecycle": Lifecycle.active, "record_version": r["v"] + 1}))
            tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=r["id"], p=_memory_props(new)).consume()
            # a dispute a merge caused stays one an unmerge can undo: this is our change, not a later edit
            tx.run("MATCH (:Memory {id: $id})-[v:VIA_ALIAS]->() WHERE v.record_version = $was SET v.record_version = $now",
                   id=r["id"], was=r["v"], now=new.record_version).consume()
            items.append(("memory", r["id"], new.record_version, "upsert"))
        return items

    def _mark_stale(self, tx: ManagedTransaction, namespace: str, sources: list[str], why: str,
                    skip: set[str]) -> list[tuple]:
        """SPEC 5.1 reconsolidation: records derived from a corrected/deleted source (reverse DERIVED_FROM links,
        bounded hops, never a graph scan) become `candidate` + `stale` tags in the SAME transaction, so normal
        recall excludes them until regenerated or revalidated. A correction that supersedes its source is not stale."""
        items, frontier, seen = [], list(sources), set(skip) | set(sources)
        for _ in range(self.stale_depth):
            rows = tx.run("UNWIND $src AS s MATCH (d:Memory {namespace: $ns})-[:DERIVED_FROM]->(m:Memory {id: s}) "
                          "WHERE d.lifecycle IN ['active', 'disputed'] AND NOT (d)-[:SUPERSEDES]->(m) "
                          "AND NOT d.id IN $seen SET d._lock = true "
                          "RETURN DISTINCT d.id AS id, d.doc AS doc, d.record_version AS v",
                          src=frontier, ns=namespace, seen=list(seen)).data()
            frontier = []
            for r in rows:
                rec = MemoryRecord.model_validate_json(r["doc"])
                tags = list(dict.fromkeys(rec.tags + [STALE_TAG, f"{STALE_TAG}:{why}:{sources[0]}"]))
                new = _valid(rec.model_copy(update={"lifecycle": Lifecycle.candidate, "tags": tags,
                                                     "record_version": r["v"] + 1}))
                tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=r["id"], p=_memory_props(new)).consume()
                items.append(("memory", r["id"], new.record_version, "upsert"))
                frontier.append(r["id"])
            seen |= set(frontier)
            if not frontier:
                break
        return items

    # ---------- retention (WP-12, SPEC 5.1); called only through the capture door ----------

    @staticmethod
    def _protections(tx: ManagedTransaction, namespace: str, ids: list[str], lock: bool) -> dict[str, list[str]]:
        """Protection rules that hold NOW for each record: pinned, active commitment, unresolved contradiction,
        supporting evidence of an open record, dependency of an open goal. `lock` (commit time) takes the open goals'
        write locks first, so a concurrent goal update cannot slip between this check and the archive."""
        rows = tx.run(
            "UNWIND $ids AS i MATCH (m:Memory {id: i, namespace: $ns}) RETURN m.id AS id, "
            "coalesce(m.pinned, false) AS pinned, (m.kind = 'prospective' AND m.lifecycle = 'active') AS commitment, "
            "(m.lifecycle = 'disputed' OR EXISTS { MATCH (m)-[:CONTRADICTS]-(o:Memory) "
            "  WHERE o.lifecycle IN ['active', 'disputed', 'candidate'] }) AS conflict, "
            "EXISTS { MATCH (d:Memory)-[:DERIVED_FROM]->(m) WHERE d.lifecycle IN ['active', 'disputed'] "
            "  AND NOT (d)-[:SUPERSEDES]->(m) } AS evidence", ids=ids, ns=namespace).data()
        goals = tx.run("MATCH (g:Goal {namespace: $ns}) WHERE g.status IN $open "
                       + ("SET g._lock = true " if lock else "") + "RETURN g.id AS id, g.doc AS doc",
                       ns=namespace, open=list(OPEN_GOALS)).data()
        refs: dict[str, str] = {}
        for g in goals:
            doc = json.loads(g["doc"])
            for ref in doc.get("source_refs", []) + doc.get("authorization_refs", []) + doc.get("outcome_ids", []):
                refs.setdefault(str(ref), g["id"])
        out = {}
        for r in rows:
            rules = [name for name in ("pinned", "commitment", "conflict", "evidence") if r[name]]
            rules = [{"pinned": "user-pinned", "commitment": "active commitment", "conflict": "unresolved contradiction",
                      "evidence": "supporting evidence of an open record"}[x] for x in rules]
            if goal := next((gid for ref, gid in refs.items() if r["id"] in ref), None):
                rules.append(f"dependency of open goal {goal}")
            out[r["id"]] = rules
        return out

    def protections(self, namespace: str, ids: Collection[str]) -> dict[str, list[str]]:
        return self._tx(lambda tx: self._protections(tx, namespace, _ids(ids), lock=False), write=False)

    def archive_memory(self, namespace: str, record_id: str, expected_version: int, reason: str,
                       idempotency_key: str | None = None) -> WriteResult:
        """active -> archived (out of ordinary recall, history kept). Protection is rechecked here, in the commit
        transaction, against current canonical state: Protected/VersionConflict means nothing was written."""
        rid = str(record_id)

        def op(tx):
            if self._tombstoned(tx, rid):
                raise NotFound(rid)
            cur = self._lock_version(tx, "Memory", "record_version", rid, namespace)
            if cur["v"] != expected_version:
                raise VersionConflict(rid, cur["v"])
            rec = MemoryRecord.model_validate_json(
                tx.run("MATCH (m:Memory {id: $id}) RETURN m.doc AS d", id=rid).single()["d"])
            if rec.lifecycle != Lifecycle.active:
                raise Protected(rid, [f"lifecycle is {rec.lifecycle.value}, not active"])
            if rules := self._protections(tx, namespace, [rid], lock=True).get(rid):
                raise Protected(rid, rules)
            new = _valid(rec.model_copy(update={
                "lifecycle": Lifecycle.archived, "record_version": cur["v"] + 1,
                "retention": rec.retention.model_copy(update={"policy": f"archived: {reason}"})}))
            tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=rid, p=_memory_props(new)).consume()
            return "memory", rid, new.record_version, "upsert"
        return self._write(namespace, idempotency_key, op)

    def unarchive_memory(self, namespace: str, record_id: str, expected_version: int, at: datetime,
                         idempotency_key: str | None = None) -> WriteResult:
        """archived -> active, the inverse of `archive_memory`; last access becomes `at` so its age restarts."""
        rid = str(record_id)

        def op(tx):
            if self._tombstoned(tx, rid):
                raise NotFound(rid)
            cur = self._lock_version(tx, "Memory", "record_version", rid, namespace)
            if cur["v"] != expected_version:
                raise VersionConflict(rid, cur["v"])
            rec = MemoryRecord.model_validate_json(
                tx.run("MATCH (m:Memory {id: $id}) RETURN m.doc AS d", id=rid).single()["d"])
            if rec.lifecycle != Lifecycle.archived:
                raise Protected(rid, [f"lifecycle is {rec.lifecycle.value}, not archived"])
            new = _valid(rec.model_copy(update={
                "lifecycle": Lifecycle.active, "record_version": cur["v"] + 1,
                "access": rec.access.model_copy(update={"last_access": at}),
                "retention": rec.retention.model_copy(update={"policy": None})}))
            tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=rid, p=_memory_props(new)).consume()
            return "memory", rid, new.record_version, "upsert"
        return self._write(namespace, idempotency_key, op)

    def archived_memories(self, namespace: str, scopes: Collection[Scope], limit: int) -> list[MemoryRecord]:
        rows = self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {namespace: $ns, lifecycle: 'archived'}) WHERE m.scope IN $sc "
            "RETURN m.doc AS doc ORDER BY m.event_time DESC, m.id LIMIT $n",
            ns=namespace, sc=[Scope(x).value for x in scopes], n=limit).data(), write=False)
        return [MemoryRecord.model_validate_json(r["doc"]) for r in rows]

    def without_questions(self, namespace: str, scopes: Collection[Scope], limit: int) -> list[MemoryRecord]:
        """Memories in ordinary recall that carry no saved question (WP-36), newest first. Matches the stored JSON:
        inside a string value its quotes would be escaped, so note text cannot look like the field."""
        rows = self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {namespace: $ns}) WHERE m.scope IN $sc AND m.lifecycle IN ['active', 'disputed'] "
            "AND NOT m.doc CONTAINS $has RETURN m.doc AS doc ORDER BY m.event_time DESC, m.id LIMIT $n",
            ns=namespace, sc=[Scope(x).value for x in scopes], has='"questions":["', n=limit).data(), write=False)
        return [MemoryRecord.model_validate_json(r["doc"]) for r in rows]

    def touch_access(self, namespaces: Collection[str], ids: Collection[str], at: datetime) -> int:
        """Recall metadata only (last access, count): no version, no outbox, never confidence or support (SPEC 5.1).
        ponytail: a concurrent full-record write may drop one increment; access is metadata, not canonical truth."""
        def work(tx):
            rows = tx.run("UNWIND $ids AS i MATCH (m:Memory {id: i}) WHERE m.namespace IN $nss SET m._lock = true "
                          "RETURN m.id AS id, m.doc AS doc", ids=_ids(ids), nss=list(namespaces)).data()
            for r in rows:
                rec = MemoryRecord.model_validate_json(r["doc"])
                acc = Access(last_access=at, access_count=rec.access.access_count + 1)
                tx.run("MATCH (m:Memory {id: $id}) SET m.doc = $d, m.last_access = $t", id=r["id"],
                       d=rec.model_copy(update={"access": acc}).model_dump_json(), t=at.isoformat()).consume()
            return len(rows)
        return self._tx(work, write=True)

    def expire_event(self, namespace: str, event_id: str, reason: str, idempotency_key: str | None = None) -> WriteResult:
        """Raw-trace expiry: the text goes, content-free metadata + SHA-256 stay so retained memories keep their
        provenance. Refused (Protected) while it supports a pinned, disputed or active-commitment record."""
        eid = str(event_id)

        def op(tx):
            row = tx.run("MATCH (e:Event {id: $id, namespace: $ns}) SET e._lock = true RETURN e.content AS c, "
                         "EXISTS { MATCH (m:Memory)-[:SUPPORTED_BY]->(e) WHERE coalesce(m.pinned, false) "
                         "OR m.lifecycle = 'disputed' OR (m.kind = 'prospective' AND m.lifecycle = 'active') } AS p",
                         id=eid, ns=namespace).single()
            if row is None:
                raise NotFound(eid)
            if row["p"]:
                raise Protected(eid, ["supports a pinned, disputed or active-commitment record"])
            if row["c"] is not None:
                tx.run("MATCH (e:Event {id: $id}) SET e.content = null, e.content_sha256 = $h, e.purged_at = $t, "
                       "e.purge_reason = $r", id=eid, h=hashlib.sha256(row["c"].encode()).hexdigest(), t=_now(),
                       r=reason).consume()
            return "event", eid, 1, None
        return self._write(namespace, idempotency_key, op)

    def memory_page(self, after: str, limit: int) -> list[MemoryRecord]:
        """One page of canonical memories across namespaces, ordered by id (the retention cursor)."""
        rows = self._tx(lambda tx: tx.run("MATCH (m:Memory) WHERE m.id > $a RETURN m.doc AS doc ORDER BY m.id LIMIT $n",
                                          a=after, n=limit).data(), write=False)
        return [MemoryRecord.model_validate_json(r["doc"]) for r in rows]

    def event_page(self, after: str, limit: int) -> list[dict]:
        rows = self._tx(lambda tx: tx.run(
            "MATCH (e:Event) WHERE e.id > $a RETURN e.id AS id, e.namespace AS namespace, e.recorded_at AS recorded_at, "
            "e.content IS NOT NULL AS has_text ORDER BY e.id LIMIT $n", a=after, n=limit).data(), write=False)
        return [dict(r) for r in rows]

    def compact_outbox(self, acked_before: datetime, limit: int) -> int:
        """Derived-storage compaction: acknowledged outbox events older than the window (content-free)."""
        return self._tx(lambda tx: tx.run(
            "MATCH (o:Outbox) WHERE o.acked = true AND o.acked_at < $t WITH o LIMIT $n DELETE o RETURN count(*) AS n",
            t=acked_before.isoformat(), n=limit).single()["n"], write=True)

    # ---------- deleted text on disk (WP-33, decisions.md #78) ----------

    def last_text_removal(self) -> str | None:
        """When text was last removed (a memory deleted, a source event emptied): what a purge must be newer than."""
        return self._tx(lambda tx: tx.run(
            "OPTIONAL MATCH (t:Tombstone) WITH max(t.deleted_at) AS d OPTIONAL MATCH (e:Event) "
            "WHERE e.purged_at IS NOT NULL WITH d, max(e.purged_at) AS p "
            "RETURN CASE WHEN d IS NULL OR p > d THEN p ELSE d END AS at").single()["at"], write=False)

    def scrub(self, filler_bytes: int, settle_seconds: float) -> None:
        """Get the text of deleted records out of the database files. Neo4j only marks it as free space, and its
        indexes and transaction log keep their own copies.

        The indexes over text are built again; entity names no record refers to any more go; then `filler_bytes` of
        dots are written and deleted, which takes over the freed space and fills the current log file, so the next
        checkpoint can drop it. Neo4j hands freed space out again only after a moment: `settle_seconds`. Leftovers of
        an interrupted run go first.

        A live value shorter than its block keeps the end of an older text behind it (WP-34), so every record is then
        written again as it is, onto the dots, and the space it left is filled in turn: at most half of
        `filler_bytes` between two fillings. Changes no canonical record."""
        def rebuild(tx: ManagedTransaction) -> None:  # one transaction: a crash never leaves the schema without them
            for name, create in TEXT_INDEXES.items():
                tx.run(f"DROP INDEX {name} IF EXISTS").consume()
                tx.run(create).consume()

        def drop_filler(tx: ManagedTransaction) -> int:
            return tx.run("MATCH (f:Filler) WITH f LIMIT $n DELETE f RETURN count(*) AS n",
                          n=FILLER_BATCH).single()["n"]

        def add_filler(tx: ManagedTransaction, nodes: int) -> None:
            tx.run("UNWIND range(1, $n) AS i CREATE (f:Filler {text: $text}) SET f += $short", n=nodes,
                   text="." * FILLER_TEXT, short={f"s{i}": "." * FILLER_SHORT for i in range(FILLER_SHORTS)}).consume()

        def fill() -> None:
            nonlocal size
            time.sleep(settle_seconds)
            size += FILLER_GROWTH if size else filler_bytes  # the last one filled all; writes went on since
            for left in range(max(1, size // FILLER_TEXT), 0, -FILLER_BATCH):
                self._tx(lambda tx, n=min(left, FILLER_BATCH): add_filler(tx, n), write=True)
            while self._tx(drop_filler, write=True):
                pass

        size = 0

        def rewrite(tx: ManagedTransaction, after: int) -> dict:
            """The next records in node order, locked before they are read: a concurrent write is never undone.
            Not the outbox counter: it holds no text, and every write waits for it."""
            return tx.run(
                "MATCH (n) WHERE id(n) > $after AND NOT n:OutboxCounter WITH n ORDER BY id(n) LIMIT $limit SET n._lock = true "
                "WITH n REMOVE n._lock WITH n, properties(n) AS p SET n = {} SET n = p "
                "RETURN max(id(n)) AS last, sum(reduce(t = 0, k IN keys(p) | t + CASE WHEN p[k] IS :: STRING "
                "THEN size(p[k]) + $block ELSE 0 END)) AS bytes",
                after=after, limit=REWRITE_BATCH, block=TEXT_BLOCK).single()

        self._text_index_ready.clear()  # word searches wait for the new index instead of failing or missing records
        self._text_index_builds += 1
        try:
            self._tx(rebuild, write=True)
            with self.driver.session(database=self.database) as s:
                s.run("CALL db.awaitIndexes($t)", t=TEXT_INDEX_WAIT_SECONDS).consume()
        finally:
            self._text_index_ready.set()
        self._tx(lambda tx: tx.run("MATCH (e:Entity) WHERE NOT (e)--() DELETE e").consume(), write=True)
        while self._tx(drop_filler, write=True):
            pass
        fill()
        self._tx(lambda tx: tx.run(
            "MATCH ()-[r]->() WHERE size(keys(r)) > 0 SET r._lock = true WITH r REMOVE r._lock "
            "WITH r, properties(r) AS p SET r = {} SET r = p").consume(), write=True)
        after, unfilled = -1, 0
        while (got := self._tx(lambda tx: rewrite(tx, after), write=True))["last"] is not None:
            after, unfilled = got["last"], unfilled + got["bytes"]
            if unfilled > filler_bytes // 2:
                fill()
                unfilled = 0
        fill()

    def tombstones(self) -> list[dict]:
        """The content-free deletion ledger as stored in the graph."""
        rows = self._tx(lambda tx: tx.run("MATCH (t:Tombstone) RETURN properties(t) AS p ORDER BY t.id").data(),
                        write=False)
        return [dict(r["p"]) for r in rows]

    def ensure_tombstone(self, entry: dict) -> bool:
        """Restore: re-create a tombstone from the deletion ledger (True if it was missing)."""
        return self._tx(lambda tx: tx.run(
            "MERGE (t:Tombstone {id: $id}) ON CREATE SET t.namespace = $ns, t.record_type = $rt, t.kind = $k, "
            "t.last_version = $v, t.deleted_at = $at, t.from_ledger = true, t._new = true "
            "WITH t, coalesce(t._new, false) AS fresh REMOVE t._new RETURN fresh",
            id=entry["id"], ns=entry["namespace"], rt=entry.get("record_type", "memory"), k=entry.get("kind"),
            v=entry.get("last_version"), at=entry.get("deleted_at")).single()["fresh"], write=True)

    def get_memory(self, namespace: str, scopes: Collection[Scope], record_id: str) -> MemoryRecord | None:
        r = self._tx(lambda tx: tx.run(
            "MATCH (m:Memory {id: $id, namespace: $ns}) WHERE m.scope IN $scopes RETURN m.doc AS doc",
            id=str(record_id), ns=namespace, scopes=[Scope(x).value for x in scopes]).single(), write=False)
        return MemoryRecord.model_validate_json(r["doc"]) if r else None

    def get_memories(self, namespace: str, scopes: Collection[Scope], ids: Collection[str]) -> dict[str, MemoryRecord]:
        """Batch read; ids outside namespace/scope are simply absent from the result."""
        rows = self._tx(lambda tx: tx.run(
            "UNWIND $ids AS i MATCH (m:Memory {id: i, namespace: $ns}) WHERE m.scope IN $scopes RETURN m.doc AS doc",
            ids=[str(i) for i in ids], ns=namespace, scopes=[Scope(x).value for x in scopes]).data(), write=False)
        recs = [MemoryRecord.model_validate_json(r["doc"]) for r in rows]
        return {str(r.id): r for r in recs}

    def iter_memories(self, page: int):
        """Every canonical memory in all namespaces, paged by id (used by reindex)."""
        after = ""
        while True:
            rows = self._tx(lambda tx: tx.run(
                "MATCH (m:Memory) WHERE m.id > $a RETURN m.id AS id, m.doc AS doc ORDER BY m.id LIMIT $n",
                a=after, n=page).data(), write=False)
            if not rows:
                return
            for r in rows:
                yield MemoryRecord.model_validate_json(r["doc"])
            after = rows[-1]["id"]

    def memory_count(self) -> int:
        return self._tx(lambda tx: tx.run("MATCH (m:Memory) RETURN count(m) AS n").single()["n"], write=False)

    def outbox_pending_count(self) -> int:
        return self._tx(lambda tx: tx.run(
            "MATCH (o:Outbox) WHERE o.acked = false RETURN count(o) AS n").single()["n"], write=False)

    # ---------- retrieval reads (WP-06). `pairs` = allowed [namespace, scope] pairs; nothing else is visible ----------

    def fulltext(self, pairs: list[list[str]], terms: list[str], lifecycles: list[str],
                 limit: int, time_range: tuple | None = None) -> list[tuple[MemoryRecord, float]]:
        """Lexical candidates from the `memory_content` full-text index (english analyzer), filtered BEFORE the limit
        (visibility, lifecycle and event-time window alike).
        `terms` must be plain word tokens; they are lowercased so Lucene operators (AND/OR/NOT) cannot appear."""
        words = [t.lower() for t in terms if t.isalnum()]
        if not words:
            return []
        while True:
            self._text_index_ready.wait(TEXT_INDEX_WAIT_SECONDS)
            build = self._text_index_builds
            try:
                rows = self._tx(lambda tx: tx.run(
                    "CALL db.index.fulltext.queryNodes('memory_content', $q) YIELD node, score "
                    "WHERE [node.namespace, node.scope] IN $pairs AND node.lifecycle IN $lc " + _in_window("node") +
                    "RETURN node.doc AS doc, score LIMIT $n",
                    q=" ".join(words), pairs=pairs, lc=lifecycles, n=limit, **_window(time_range)).data(), write=False)
            except ClientError:
                if build == self._text_index_builds:
                    raise
                continue  # the index was replaced under this search (WP-33 `scrub`): ask the new one
            if build == self._text_index_builds:
                break
        return [(MemoryRecord.model_validate_json(r["doc"]), float(r["score"])) for r in rows]

    def ids_in_window(self, pairs: list[list[str]], lifecycles: list[str], time_range: tuple,
                      limit: int) -> list[str]:
        """Visible memory ids whose event time falls in `time_range` (start/end inclusive, either may be None).
        ponytail: scans the visible namespace/scope rows; add an event_time index if windows over 100k get slow."""
        return [r["id"] for r in self._tx(lambda tx: tx.run(
            "MATCH (m:Memory) WHERE [m.namespace, m.scope] IN $pairs AND m.lifecycle IN $lc " + _in_window("m") +
            "RETURN m.id AS id LIMIT $n", pairs=pairs, lc=lifecycles, n=limit, **_window(time_range)).data(),
            write=False)]

    def neighbors(self, pairs: list[list[str]], seeds: list[str], hops: int, lifecycles: list[str],
                  limit: int) -> list[tuple[MemoryRecord, dict]]:
        """Bounded neighborhood of `seeds` over entity/contradiction/derivation/supersession links. Every memory on
        the path (not only the endpoint) must be visible, so a private record is never even traversed."""
        hops = int(hops)
        if hops < 1 or not seeds:
            return []
        rows = self._tx(lambda tx: tx.run(
            "MATCH (s:Memory) WHERE s.id IN $seeds "
            f"MATCH p = (s)-[:ABOUT|CONTRADICTS|DERIVED_FROM|SUPERSEDES*1..{hops}]-(n:Memory) "
            "WHERE NOT n.id IN $seeds AND [n.namespace, n.scope] IN $pairs AND n.lifecycle IN $lc "
            "AND all(x IN nodes(p) WHERE NOT x:Memory OR [x.namespace, x.scope] IN $pairs) "
            "WITH n, s, p ORDER BY length(p) "
            "WITH n, collect({seed: s.id, rels: [r IN relationships(p) | type(r)], "
            "via: [x IN nodes(p) WHERE x:Entity | x.name]})[0] AS why "
            "RETURN n.doc AS doc, why LIMIT $n",
            seeds=seeds, pairs=pairs, lc=lifecycles, n=limit).data(), write=False)
        return [(MemoryRecord.model_validate_json(r["doc"]), r["why"]) for r in rows]

    def commitments(self, pairs: list[list[str]], due_by: datetime, limit: int) -> list[MemoryRecord]:
        """Active prospective memories that are due (valid_from unset or <= due_by), most important first."""
        rows = self._tx(lambda tx: tx.run(
            "MATCH (m:Commitment) WHERE [m.namespace, m.scope] IN $pairs AND m.lifecycle = 'active' "
            "RETURN m.doc AS doc", pairs=pairs).data(), write=False)
        recs = [MemoryRecord.model_validate_json(r["doc"]) for r in rows]
        due = [r for r in recs if r.valid_from is None or r.valid_from <= due_by]
        return sorted(due, key=lambda r: -r.importance)[:limit]

    def active_goals(self, pairs: list[list[str]], limit: int) -> list[Goal]:
        rows = self._tx(lambda tx: tx.run(
            "MATCH (g:Goal) WHERE [g.namespace, g.scope] IN $pairs AND g.status IN ['active', 'blocked'] "
            "RETURN g.doc AS doc ORDER BY g.priority DESC LIMIT $n", pairs=pairs, n=limit).data(), write=False)
        return [Goal.model_validate_json(r["doc"]) for r in rows]

    def is_tombstoned(self, record_id: str) -> bool:
        return self._tx(lambda tx: self._tombstoned(tx, str(record_id)), write=False)

    @staticmethod
    def _link_memory(tx: ManagedTransaction, r: MemoryRecord) -> None:
        """Rebuild outgoing relations from the record. Targets outside the namespace are never linked."""
        rid = str(r.id)
        tx.run("MATCH (m:Memory {id: $id})-[x:SUPERSEDES|CONTRADICTS|DERIVED_FROM|ABOUT|SUPPORTED_BY]->() DELETE x",
               id=rid).consume()
        for rel, ids in (("SUPERSEDES", r.revision.supersedes), ("CONTRADICTS", r.revision.contradicts),
                         ("DERIVED_FROM", r.provenance.source_memory_ids)):
            tx.run(f"MATCH (m:Memory {{id: $id}}) UNWIND $ids AS t "
                   f"MATCH (x:Memory {{id: t, namespace: m.namespace}}) MERGE (m)-[:{rel}]->(x)",
                   id=rid, ids=_ids(ids)).consume()
        tx.run("MATCH (m:Memory {id: $id}) UNWIND $ids AS t "
               "MATCH (e:Event {id: t, namespace: m.namespace}) MERGE (m)-[:SUPPORTED_BY]->(e)",
               id=rid, ids=_ids(r.provenance.source_event_ids)).consume()
        tx.run("MATCH (m:Memory {id: $id}) UNWIND $names AS n "
               "MERGE (e:Entity {key: n.key}) ON CREATE SET e.namespace = m.namespace, e.name = n.name "
               "MERGE (m)-[:ABOUT]->(e)", id=rid,
               names=[{"key": entity_key(r.namespace, n), "name": n} for n in r.entity_refs]).consume()

    # ---------- source events ----------

    def record_event(self, namespace: str, scope: Scope, event_id: str, occurred_at: datetime, source_actor: str,
                     source_type: str, content: str, idempotency_key: str | None = None,
                     extraction: bool = False) -> WriteResult:
        """Store a raw source event (provenance target). Not projected, so no outbox event. `extraction` (WP-20) also
        writes a pending-extraction marker in the same transaction, so a crash before the job is enqueued is
        recovered from the marker (`pending_extractions`)."""
        if occurred_at.tzinfo is None:
            raise InvalidWrite("occurred_at must be timezone-aware")
        eid = str(event_id)

        def op(tx):
            if self._tombstoned(tx, eid):
                raise Resurrection(eid)
            if tx.run("MATCH (e:Event {id: $id}) RETURN e.id", id=eid).single():
                raise VersionConflict(eid, 1)
            tx.run("CREATE (:Event {id: $id, namespace: $ns, scope: $scope, occurred_at: $at, source_actor: $a,"
                   " source_type: $st, content: $c, recorded_at: $t})", id=eid, ns=namespace, scope=Scope(scope).value,
                   at=occurred_at.astimezone(timezone.utc).isoformat(), a=source_actor, st=source_type, c=content,
                   t=_now()).consume()
            if extraction:  # a separate node: the event's exported shape (EventDoc) stays unchanged
                tx.run("CREATE (:ExtractionPending {event_id: $id, namespace: $ns, scope: $scope, created_at: $t})",
                       id=eid, ns=namespace, scope=Scope(scope).value, t=_now()).consume()
            return "event", eid, 1, None
        return self._write(namespace, idempotency_key, op)

    def pending_extractions(self, limit: int) -> list[dict]:
        """Submitted notes whose extraction job is not known to be enqueued yet, oldest first (bounded)."""
        return self._tx(lambda tx: tx.run(
            "MATCH (p:ExtractionPending) RETURN p.event_id AS event_id, p.namespace AS namespace, p.scope AS scope "
            "ORDER BY p.created_at, p.event_id LIMIT $n", n=limit).data(), write=False)

    def clear_extraction_marker(self, namespace: str, event_id: str) -> None:
        self._tx(lambda tx: tx.run("MATCH (p:ExtractionPending {event_id: $id, namespace: $ns}) DELETE p",
                                   id=str(event_id), ns=namespace).consume(), write=True)

    # ---------- goals ----------

    def upsert_goal(self, goal: Goal, expected_version: int | None = None,
                    idempotency_key: str | None = None) -> WriteResult:
        """expected_version None = create (goal.version must be 1); otherwise optimistic update."""
        goal = _valid(goal)
        gid = str(goal.id)

        def op(tx):
            if self._tombstoned(tx, gid):
                raise Resurrection(gid)
            if expected_version is None:
                if goal.version != 1:
                    raise InvalidWrite("a new goal starts at version 1")
                if cur := tx.run("MATCH (g:Goal {id: $id}) RETURN g.version AS v", id=gid).single():
                    raise VersionConflict(gid, cur["v"])
                new = goal
                tx.run("CREATE (g:Goal) SET g = $p", p=_goal_props(new)).consume()
            else:
                cur = self._lock_version(tx, "Goal", "version", gid, goal.namespace)
                if cur["v"] != expected_version:
                    raise VersionConflict(gid, cur["v"])
                new = goal.model_copy(update={"version": cur["v"] + 1})
                tx.run("MATCH (g:Goal {id: $id}) CREATE (:GoalVersion {goal_id: g.id, namespace: g.namespace, "
                       "version: g.version, doc: g.doc})", id=gid).consume()  # history is kept, never rewritten
                tx.run("MATCH (g:Goal {id: $id}) SET g += $p", id=gid, p=_goal_props(new)).consume()
            tx.run("MATCH (g:Goal {id: $id})-[x:DEPENDS_ON|ADVANCES]->() DELETE x", id=gid).consume()
            tx.run("MATCH (g:Goal {id: $id}) UNWIND $ids AS t MATCH (d:Goal {id: t, namespace: g.namespace}) "
                   "MERGE (g)-[:DEPENDS_ON]->(d)", id=gid, ids=_ids(new.depends_on)).consume()
            tx.run("MATCH (g:Goal {id: $id}) UNWIND $ids AS t MATCH (p:Goal {id: t, namespace: g.namespace}) "
                   "MERGE (g)-[:ADVANCES]->(p)", id=gid, ids=_ids([new.parent_id] if new.parent_id else [])).consume()
            return "goal", gid, new.version, "upsert"
        return self._write(goal.namespace, idempotency_key, op)

    def get_goal(self, namespace: str, scopes: Collection[Scope], goal_id: str) -> Goal | None:
        r = self._tx(lambda tx: tx.run(
            "MATCH (g:Goal {id: $id, namespace: $ns}) WHERE g.scope IN $scopes RETURN g.doc AS doc",
            id=str(goal_id), ns=namespace, scopes=[Scope(x).value for x in scopes]).single(), write=False)
        return Goal.model_validate_json(r["doc"]) if r else None

    def get_goals(self, namespace: str, ids: Collection[str]) -> dict[str, Goal]:
        """Goals by id in one namespace, any scope (reference checks); missing ids are absent."""
        rows = self._tx(lambda tx: tx.run("MATCH (g:Goal) WHERE g.id IN $ids AND g.namespace = $ns RETURN g.doc AS doc",
                                          ids=_ids(ids), ns=namespace).data(), write=False)
        goals = [Goal.model_validate_json(r["doc"]) for r in rows]
        return {str(g.id): g for g in goals}

    def goals_by_status(self, statuses: Collection[str], limit: int) -> list[Goal]:
        """Across namespaces (the executive pass), highest priority first."""
        rows = self._tx(lambda tx: tx.run("MATCH (g:Goal) WHERE g.status IN $st RETURN g.doc AS doc "
                                          "ORDER BY g.priority DESC, g.id LIMIT $n", st=list(statuses), n=limit).data(),
                        write=False)
        return [Goal.model_validate_json(r["doc"]) for r in rows]

    def goals_in(self, namespace: str, scopes: Collection[Scope], statuses: Collection[str], limit: int) -> list[Goal]:
        """Inspection (WP-18): one namespace's goals in the given statuses, highest priority first."""
        rows = self._tx(lambda tx: tx.run("MATCH (g:Goal {namespace: $ns}) WHERE g.status IN $st AND g.scope IN $sc "
                                          "RETURN g.doc AS doc ORDER BY g.priority DESC, g.id LIMIT $n", ns=namespace,
                                          st=list(statuses), sc=[Scope(x).value for x in scopes], n=limit).data(),
                        write=False)
        return [Goal.model_validate_json(r["doc"]) for r in rows]

    def goal_versions(self, namespace: str, goal_id: str) -> list[Goal]:
        """Earlier versions of a goal, oldest first (the current one is `get_goal`)."""
        rows = self._tx(lambda tx: tx.run("MATCH (v:GoalVersion {goal_id: $id, namespace: $ns}) RETURN v.doc AS doc "
                                          "ORDER BY v.version", id=str(goal_id), ns=namespace).data(), write=False)
        return [Goal.model_validate_json(r["doc"]) for r in rows]

    def active_commitments(self, limit: int) -> list[MemoryRecord]:
        """Active prospective memories across namespaces (commitment delivery and holds)."""
        rows = self._tx(lambda tx: tx.run("MATCH (m:Commitment) WHERE m.lifecycle = 'active' RETURN m.doc AS doc "
                                          "ORDER BY m.id LIMIT $n", n=limit).data(), write=False)
        return [MemoryRecord.model_validate_json(r["doc"]) for r in rows]

    # ---------- outbox (consumed by the projector, WP-04) ----------

    def pending_outbox(self, limit: int) -> list[OutboxEvent]:
        rows = self._tx(lambda tx: tx.run(
            "MATCH (o:Outbox) WHERE o.acked = false RETURN o ORDER BY o.seq LIMIT $n", n=limit).data(), write=False)
        return [OutboxEvent(**{f: r["o"][f] for f in OutboxEvent.__dataclass_fields__}) for r in rows]

    def ack_outbox(self, seqs: Collection[int]) -> int:
        return self._tx(lambda tx: tx.run(
            "UNWIND $s AS q MATCH (o:Outbox {seq: q}) WHERE o.acked = false SET o.acked = true, o.acked_at = $t "
            "RETURN count(o) AS n", s=list(seqs), t=_now()).single()["n"], write=True)

    # ---------- namespace export / import (WP-18) ----------

    def namespace_dump(self, namespace: str) -> dict[str, list]:
        """Everything canonical in one namespace (export): memories in every lifecycle, source events (purged text
        stays purged), goals with their earlier versions, the content-free tombstones, and the entity aliases with
        their VIA_ALIAS links (WP-24)."""
        def work(tx):
            def q(cypher: str) -> list[dict]:
                return tx.run(cypher, ns=namespace).data()
            return {
                "memories": [MemoryRecord.model_validate_json(r["d"]) for r in q(
                    "MATCH (m:Memory {namespace: $ns}) RETURN m.doc AS d ORDER BY m.recorded_time, m.id")],
                "events": [dict(r["p"]) for r in q(
                    "MATCH (e:Event {namespace: $ns}) RETURN properties(e) AS p ORDER BY e.recorded_at, e.id")],
                "goals": [Goal.model_validate_json(r["d"]) for r in q(
                    "MATCH (g:Goal {namespace: $ns}) RETURN g.doc AS d ORDER BY g.id")],
                "goal_versions": [Goal.model_validate_json(r["d"]) for r in q(
                    "MATCH (v:GoalVersion {namespace: $ns}) RETURN v.doc AS d ORDER BY v.goal_id, v.version")],
                "tombstones": [dict(r["p"]) for r in q(
                    "MATCH (t:Tombstone {namespace: $ns}) RETURN properties(t) AS p ORDER BY t.id")],
                "aliases": [{"alias": EntityAlias.model_validate_json(r["d"]), "links": r["links"]} for r in q(
                    "MATCH (a:EntityAlias {namespace: $ns}) OPTIONAL MATCH (m:Memory)-[v:VIA_ALIAS]->(a) "
                    "WITH a, collect(CASE WHEN m IS NULL THEN null ELSE {memory_id: m.id, "
                    "record_version: v.record_version, prior: v.prior} END) AS links "
                    "RETURN a.doc AS d, links ORDER BY a.created_at, a.id")]}
        return self._tx(work, write=False)

    def presence(self, memory_ids: Collection[str], event_ids: Collection[str],
                 goal_ids: Collection[str]) -> dict[str, dict]:
        """Import planning: where ids already live, in any namespace: memory/goal id -> (namespace, version),
        event id -> namespace, plus every tombstoned id among them."""
        def work(tx):
            def rows(cypher: str, ids) -> list[dict]:
                return tx.run(cypher, ids=_ids(ids)).data()
            return {
                "memory": {r["id"]: (r["ns"], r["v"]) for r in rows(
                    "UNWIND $ids AS i MATCH (m:Memory {id: i}) RETURN m.id AS id, m.namespace AS ns, "
                    "m.record_version AS v", memory_ids)},
                "event": {r["id"]: r["ns"] for r in rows(
                    "UNWIND $ids AS i MATCH (e:Event {id: i}) RETURN e.id AS id, e.namespace AS ns", event_ids)},
                "goal": {r["id"]: (r["ns"], r["v"]) for r in rows(
                    "UNWIND $ids AS i MATCH (g:Goal {id: i}) RETURN g.id AS id, g.namespace AS ns, g.version AS v",
                    goal_ids)},
                "tombstoned": {r["id"] for r in rows("UNWIND $ids AS i MATCH (t:Tombstone {id: i}) RETURN t.id AS id",
                                                     [*memory_ids, *event_ids, *goal_ids])}}
        return self._tx(work, write=False)

    def import_records(self, namespace: str, memories: list[MemoryRecord], events: list[dict], goals: list[Goal],
                       goal_versions: list[Goal], aliases: list[dict] = ()) -> dict[str, list[str]]:
        """Import (WP-18) in ONE transaction; ids and versions are kept. Absent -> created; an older local version ->
        replaced by the imported one; an equal or newer local version -> untouched. A tombstoned id is never written
        (deletion wins) and an id that lives in another namespace fails the whole import. Returns the written ids.
        `aliases` (WP-24): {alias: EntityAlias, links: [{memory_id, record_version, prior}]}; absent -> created (one-hop
        rules checked), older local version -> replaced; links are added for memories present in the namespace.
        ponytail: one transaction per import; batch with a relink pass if imports outgrow ~50k records."""
        memories = [_valid(m) for m in memories]
        goals = [_valid(g) for g in goals]
        if any(x.namespace != namespace for x in [*memories, *goals, *goal_versions]):
            raise InvalidWrite("all imported records must be in the import's namespace")
        written: dict[str, list[str]] = {}

        def where(tx, label: str, vprop: str, rid: str) -> tuple[str, int] | None:
            lock = "SET n._lock = true " if label != "Event" else ""  # events are immutable: the constraint suffices
            r = tx.run(f"MATCH (n:{label} {{id: $id}}) {lock}RETURN n.namespace AS ns, n.{vprop} AS v", id=rid).single()
            if r and r["ns"] != namespace:
                raise InvalidWrite(f"{label.lower()} {rid} exists in another namespace; ids are preserved on import")
            return (r["ns"], r["v"]) if r else None

        def op(tx):
            out, mems, gls, evs = [], [], [], []
            for e in events:
                eid = str(e["id"])
                if not self._tombstoned(tx, eid) and where(tx, "Event", "recorded_at", eid) is None:
                    tx.run("CREATE (e:Event) SET e = $p", p={**e, "id": eid, "namespace": namespace}).consume()
                    evs.append(eid)
            for rec in memories:
                rid = str(rec.id)
                if self._tombstoned(tx, rid):
                    continue
                cur = where(tx, "Memory", "record_version", rid)
                if cur is None:
                    tx.run("CREATE (m:Memory) SET m = $p, m:$($label)", p=_memory_props(rec),
                           label=KIND_LABEL[rec.kind]).consume()
                elif cur[1] < rec.record_version:
                    kind = tx.run("MATCH (m:Memory {id: $id}) RETURN m.kind AS k", id=rid).single()["k"]
                    if kind != rec.kind.value:
                        raise InvalidWrite(f"memory {rid}: kind cannot change ({kind} -> {rec.kind.value})")
                    tx.run("MATCH (m:Memory {id: $id}) SET m += $p", id=rid, p=_memory_props(rec)).consume()
                else:
                    continue
                mems.append(rec)
                out.append(("memory", rid, rec.record_version, "upsert"))
            for m in mems:  # after every node exists, so links between imported records resolve
                self._link_memory(tx, m)
            for g in goals:
                gid = str(g.id)
                if self._tombstoned(tx, gid):
                    continue
                cur = where(tx, "Goal", "version", gid)
                if cur is None:
                    tx.run("CREATE (g:Goal) SET g = $p", p=_goal_props(g)).consume()
                elif cur[1] < g.version:
                    tx.run("MATCH (g:Goal {id: $id}) MERGE (v:GoalVersion {goal_id: g.id, namespace: g.namespace, "
                           "version: g.version}) ON CREATE SET v.doc = g.doc", id=gid).consume()  # history kept
                    tx.run("MATCH (g:Goal {id: $id}) SET g += $p", id=gid, p=_goal_props(g)).consume()
                else:
                    continue
                gls.append(g)
                out.append(("goal", gid, g.version, "upsert"))
            for g in gls:
                tx.run("MATCH (g:Goal {id: $id})-[x:DEPENDS_ON|ADVANCES]->() DELETE x", id=str(g.id)).consume()
                tx.run("MATCH (g:Goal {id: $id}) UNWIND $ids AS t MATCH (d:Goal {id: t, namespace: g.namespace}) "
                       "MERGE (g)-[:DEPENDS_ON]->(d)", id=str(g.id), ids=_ids(g.depends_on)).consume()
                tx.run("MATCH (g:Goal {id: $id}) UNWIND $ids AS t MATCH (p:Goal {id: t, namespace: g.namespace}) "
                       "MERGE (g)-[:ADVANCES]->(p)", id=str(g.id), ids=_ids([g.parent_id] if g.parent_id else [])).consume()
            hist = []
            for v in goal_versions:
                if tx.run("MERGE (v:GoalVersion {goal_id: $id, namespace: $ns, version: $v}) "
                          "ON CREATE SET v.doc = $d, v._new = true WITH v, coalesce(v._new, false) AS fresh "
                          "REMOVE v._new RETURN fresh", id=str(v.id), ns=namespace, v=v.version,
                          d=v.model_dump_json()).single()["fresh"]:
                    hist.append(f"{v.id}@{v.version}")
            als = []
            for x in aliases:
                a, aid = _valid(x["alias"]), str(x["alias"].id)
                if a.namespace != namespace:
                    raise InvalidWrite("all imported aliases must be in the import's namespace")
                cur = where(tx, "EntityAlias", "version", aid)
                if cur is None:
                    if a.lifecycle == "active":
                        self._create_alias(tx, a)
                    else:
                        tx.run("CREATE (x:EntityAlias) SET x = $p", p=_alias_props(a)).consume()
                elif cur[1] < a.version:
                    tx.run("MATCH (x:EntityAlias {id: $id}) SET x += $p", id=aid, p=_alias_props(a)).consume()
                else:
                    continue
                tx.run("MATCH (a:EntityAlias {id: $id}) UNWIND $links AS l MATCH (m:Memory {id: l.memory_id, "
                       "namespace: a.namespace}) MERGE (m)-[v:VIA_ALIAS]->(a) "
                       "SET v.prior = l.prior, v.record_version = l.record_version", id=aid, links=x["links"]).consume()
                als.append(aid)
                out.append(("entity_alias", aid, a.version, None))
            written.update(memory=[str(m.id) for m in mems], event=evs, goal=[str(g.id) for g in gls],
                           goal_version=hist, alias=als)
            return [("import", namespace, len(out), None), *out]
        self._write(namespace, None, op)
        return written
