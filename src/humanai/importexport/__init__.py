"""Standalone versioned JSON export/import and the synthetic demo data (SPEC 12).

An export is one namespace's canonical state: every memory version that exists as a record (superseded,
disputed and archived ones included, so revisions stay linked), its source events (purged text stays purged),
goals with their earlier versions, the content-free deletion tombstones, and (format 2, WP-24) the entity aliases
with the links an unmerge needs. IDs, provenance, timestamps, scope, revision links and deletion metadata are
preserved as they are. A format 1 document still imports (it has no aliases).

Import takes an explicitly selected document, always builds the dry-run plan first, writes nothing when the
plan has an error, and writes through the capture door (the single door for canonical writes) into the chosen
namespace. Per-record version rules make it idempotent: a repeat import writes nothing, and a deleted id is
never written again.
"""
from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field, ValidationError

from humanai import __version__
from humanai.contracts import (AssertionKey, Attribution, AttributionMode, Authorization, Contract, EntityAlias, Goal,
                               GoalStatus, MemoryRecord, Scope)

FORMAT = "humanai-export"
FORMAT_VERSION = 2
READS = (1, 2)  # format versions this build imports
NOT_INCLUDED = [
    "operational ledger (tasks, receipts, act traces, egress audit): local operations history, not memory",
    "learning evidence (data/learning.sqlite3): procedures, patterns and chapters are exported as memories; "
    "capability estimates restart from new observations",
    "working self (data/selfstate.json): neutral state, rebuilt from memory and new turns",
    "vector index: rebuilt from the imported records",
    "client profiles and tokens: never exported",
]


def _iso(v: str) -> str:
    d = datetime.fromisoformat(v)
    if d.tzinfo is None:
        raise ValueError("timestamp must carry a timezone")
    return d.astimezone(timezone.utc).isoformat()  # the store's own string form, so comparisons stay valid


IsoTime = Annotated[str, AfterValidator(_iso)]


class EventDoc(Contract):
    """A durable source event (provenance target). `content` is None once purged; the purge metadata stays."""
    id: UUID
    namespace: str
    scope: Scope
    occurred_at: IsoTime
    source_actor: str
    source_type: str
    content: str | None = None
    recorded_at: IsoTime
    purged_at: IsoTime | None = None
    content_sha256: str | None = None
    purge_reason: str | None = None


class TombstoneDoc(Contract):
    """Content-free deletion metadata: what was deleted, never what it said."""
    id: UUID
    namespace: str
    record_type: str = "memory"
    kind: str | None = None
    last_version: int | None = None
    deleted_at: IsoTime
    from_ledger: bool = False


class AliasLink(Contract):
    """A record an alias changed: the state it had before (JSON, as stored) and the version the alias left it at."""
    memory_id: UUID
    record_version: int = Field(ge=1)
    prior: str


class AliasDoc(Contract):
    alias: EntityAlias
    links: list[AliasLink] = []


class ExportDoc(Contract):
    format: Literal["humanai-export"]
    format_version: Literal[1, 2]
    exported_at: IsoTime
    source_namespace: str = Field(min_length=1)
    app_version: str
    memories: list[MemoryRecord] = []
    events: list[EventDoc] = []
    goals: list[Goal] = []
    goal_versions: list[Goal] = []
    tombstones: list[TombstoneDoc] = []
    aliases: list[AliasDoc] = []  # format 2 (WP-24)
    not_included: list[str] = []


# ---------------- export ----------------

def export(store, namespace: str, now: datetime | None = None) -> dict:
    d = store.namespace_dump(namespace)
    doc = ExportDoc(format=FORMAT, format_version=FORMAT_VERSION,
                    exported_at=(now or datetime.now(timezone.utc)).isoformat(), source_namespace=namespace,
                    app_version=__version__, memories=d["memories"],
                    events=[{k: v for k, v in e.items() if not k.startswith("_")} for e in d["events"]],
                    goals=d["goals"], goal_versions=d["goal_versions"],
                    tombstones=[{k: v for k, v in t.items() if k in TombstoneDoc.model_fields} for t in d["tombstones"]],
                    aliases=d["aliases"], not_included=NOT_INCLUDED)
    return doc.model_dump(mode="json")


# ---------------- import plan (pure) ----------------

def parse(raw: dict) -> tuple[ExportDoc | None, list[str]]:
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        return None, [f"not a {FORMAT} document (missing or wrong `format`)"]
    if raw.get("format_version") not in READS:
        return None, [f"format_version {raw.get('format_version')!r} is not supported (this build reads "
                      f"{', '.join(map(str, READS))})"]
    try:
        return ExportDoc.model_validate(raw), []
    except ValidationError as e:
        return None, [f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()]


def referenced_ids(doc: ExportDoc) -> dict[str, set[str]]:
    """Every id the plan needs to look up in the target store."""
    mem = {str(m.id) for m in doc.memories} | {str(t.id) for t in doc.tombstones}
    for m in doc.memories:
        mem |= {str(x) for x in [*m.revision.supersedes, *m.revision.contradicts, *m.provenance.source_memory_ids,
                                 *([m.revision.superseded_by] if m.revision.superseded_by else [])]}
    ev = {str(e.id) for e in doc.events} | {str(x) for m in doc.memories for x in m.provenance.source_event_ids}
    return {"memory": mem, "event": ev, "goal": {str(g.id) for g in doc.goals}}


def remap(doc: ExportDoc, namespace: str) -> ExportDoc:
    """The same records in the chosen namespace (ids unchanged)."""
    def ns(xs):
        return [x.model_copy(update={"namespace": namespace}) for x in xs]
    return doc.model_copy(update={"memories": ns(doc.memories), "events": ns(doc.events), "goals": ns(doc.goals),
                                  "goal_versions": ns(doc.goal_versions), "tombstones": ns(doc.tombstones),
                                  "aliases": [x.model_copy(update={"alias": x.alias.model_copy(
                                      update={"namespace": namespace})}) for x in doc.aliases]})


def plan(doc: ExportDoc, namespace: str, allowed: list[Scope], present: dict, max_items: int) -> dict:
    """The dry-run report: one action per record, errors (nothing may be written) and warnings.

    `present` is `GraphStore.presence(...)` for `referenced_ids(doc)`. Actions: memory/goal create | update (older
    local version) | unchanged (same version) | kept_newer (newer local version) | skipped_deleted (tombstoned
    here: deletion wins) | conflict (id in another namespace: an error); event create | unchanged | skipped_deleted
    | conflict; tombstone delete (the record exists here and is deleted) | tombstone (recorded) | unchanged."""
    items, errors, warnings = [], [], []
    tomb = present["tombstoned"]

    def add(kind: str, rid: str, action: str, detail: str = "") -> None:
        items.append({"type": kind, "id": rid, "action": action, "detail": detail})
        if action == "conflict":
            errors.append(f"{kind} {rid}: {detail}")

    for kind, xs in (("memory", doc.memories), ("event", doc.events), ("goal", doc.goals),
                     ("tombstone", doc.tombstones)):
        dup = [k for k, n in Counter(str(x.id) for x in xs).items() if n > 1]
        errors += [f"{kind} {k}: duplicate id in the document" for k in dup]
    both = {str(m.id) for m in doc.memories} & {str(t.id) for t in doc.tombstones}
    errors += [f"memory {k}: both a record and a tombstone in the document" for k in sorted(both)]
    for x in [*doc.memories, *doc.events, *doc.goals, *(a.alias for a in doc.aliases)]:
        if x.scope not in allowed:
            errors.append(f"{type(x).__name__} {x.id}: scope {x.scope.value!r} not allowed for this profile")

    def versioned(kind: str, rid: str, version: int) -> None:
        if rid in tomb:
            return add(kind, rid, "skipped_deleted", "deleted here; a deleted id is never written again")
        cur = present[kind].get(rid)
        if cur is None:
            return add(kind, rid, "create")
        if cur[0] != namespace:
            return add(kind, rid, "conflict", f"exists in namespace {cur[0]!r}; ids are preserved on import, so one "
                                              "document cannot be imported into two namespaces of one install")
        add(kind, rid, "update" if cur[1] < version else "unchanged" if cur[1] == version else "kept_newer",
            f"local version {cur[1]}, imported {version}")

    for e in doc.events:
        rid = str(e.id)
        if rid in tomb:
            add("event", rid, "skipped_deleted")
        elif (ns := present["event"].get(rid)) is None:
            add("event", rid, "create")
        elif ns != namespace:
            add("event", rid, "conflict", f"exists in namespace {ns!r}")
        else:
            add("event", rid, "unchanged")
    for m in doc.memories:
        versioned("memory", str(m.id), m.record_version)
    for g in doc.goals:
        versioned("goal", str(g.id), g.version)
    for t in doc.tombstones:
        rid, cur = str(t.id), present["memory"].get(str(t.id))
        if cur is not None and cur[0] != namespace:
            add("tombstone", rid, "conflict", f"the deleted record exists in namespace {cur[0]!r}")
        else:
            add("tombstone", rid, "delete" if cur else "unchanged" if rid in tomb else "tombstone")
    known_mem = {str(m.id) for m in doc.memories} | {str(t.id) for t in doc.tombstones} | tomb | {
        k for k, (ns, _) in present["memory"].items() if ns == namespace}
    known_ev = {str(e.id) for e in doc.events} | {k for k, ns in present["event"].items() if ns == namespace}
    for m in doc.memories:
        refs = [*m.revision.supersedes, *m.revision.contradicts, *m.provenance.source_memory_ids,
                *([m.revision.superseded_by] if m.revision.superseded_by else [])]
        warnings += [f"memory {m.id} refers to memory {r}, which is neither in the document nor here: "
                     "that link is not created" for r in refs if str(r) not in known_mem]
        warnings += [f"memory {m.id} cites source event {r}, which is neither in the document nor here"
                     for r in m.provenance.source_event_ids if str(r) not in known_ev]
    counts: dict[str, Counter] = {}
    for it in items:
        counts.setdefault(it["type"], Counter())[it["action"]] += 1
    shown = [it for it in items if it["action"] != "unchanged"]
    return {"namespace": namespace, "source_namespace": doc.source_namespace, "format_version": doc.format_version,
            "valid": not errors, "errors": errors, "warnings": warnings,
            "counts": {k: dict(v) for k, v in counts.items()} | {"goal_version": {"in_document": len(doc.goal_versions)},
                                                                 "alias": {"in_document": len(doc.aliases)}},
            "items": shown[:max_items], "items_not_shown": max(0, len(shown) - max_items)}


def run(capture, store, raw: dict, namespace: str, allowed: list[Scope], dry_run: bool, max_items: int) -> dict:
    """Validate and plan (always); when not a dry run and the plan is valid, write through the capture door."""
    doc, errors = parse(raw)
    if doc is None:
        return {"dry_run": dry_run, "namespace": namespace, "valid": False, "errors": errors, "warnings": [],
                "written": None, "detail": "nothing written: the document is invalid"}
    doc = remap(doc, namespace)
    ids = referenced_ids(doc)
    rep = {"dry_run": dry_run, **plan(doc, namespace, allowed, store.presence(ids["memory"], ids["event"],
                                                                                 ids["goal"]), max_items)}
    if dry_run or not rep["valid"]:
        return {**rep, "written": None, "detail": "dry run: nothing written" if dry_run else
                "nothing written: the plan has errors"}
    out = capture.import_namespace(namespace, doc.memories, [e.model_dump(mode="json") for e in doc.events],
                                   doc.goals, doc.goal_versions, [t.model_dump(mode="json") for t in doc.tombstones],
                                   [{"alias": a.alias, "links": [x.model_dump(mode="json") for x in a.links]}
                                    for a in doc.aliases])
    return {**rep, **out, "detail": "imported"}


# ---------------- synthetic demonstration data (explicit `humanai demo` only) ----------------

_DEMO = uuid.UUID("0d6a1f3e-5c2b-4e8a-9f71-3b2c4d5e6f70")
DEMO_ANCHOR = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)  # fixed, so every run builds the same document


def demo_id(name: str) -> UUID:
    return uuid.uuid5(_DEMO, name)


def demo_bundle(now: datetime | None = None) -> dict:
    """A small synthetic export: a corrected preference (superseded chain), a tool-verified episode with its
    source event, a candidate procedure derived from it, a labeled dream hypothesis, a deleted record (tombstone
    only) and a goal with a completed sub-goal that has history. Nothing personal; ids and times are fixed, so the
    document is the same on every run and a repeat import writes nothing."""
    now = (now or DEMO_ANCHOR).replace(microsecond=0)
    t = {k: (now - timedelta(days=d)) for k, d in (("pref", 10), ("fix", 7), ("test", 5), ("dream", 3), ("del", 2))}
    ns = "demo"

    def ev(name, when, actor, stype, text):
        return {"id": str(demo_id("event:" + name)), "namespace": ns, "scope": "project", "occurred_at": when.isoformat(),
                "source_actor": actor, "source_type": stype, "content": text, "recorded_at": when.isoformat()}

    def mem(name, when, kind, text, status, actor, stype, event, version=1, lifecycle="active", **kw):
        base = {"id": str(demo_id("memory:" + name)), "record_version": version, "namespace": ns, "scope": "project",
                "kind": kind, "content": text, "event_time": when.isoformat(), "recorded_time": when.isoformat(),
                "provenance": {"source_actor": actor, "source_type": stype,
                               "source_event_ids": [str(demo_id("event:" + event))] if event else [],
                               "source_memory_ids": [str(demo_id("memory:" + x)) for x in kw.pop("sources", [])],
                               "evidence_excerpt": kw.pop("evidence", None)},
                "epistemic_status": status, "confidence": kw.pop("confidence", 0.9), "importance": 0.6,
                "salience": 0.6, "access": {"access_count": 0}, "lifecycle": lifecycle, "revision": kw.pop("revision", {}),
                "indexing": {"content_version": version, "status": "pending"},
                "retention": {"sensitivity": "normal", "protected": False},
                "attribution": kw.pop("attribution", {"mode": "direct"}), "tags": ["demo", *kw.pop("tags", [])]}
        return MemoryRecord.model_validate({**base, **kw}).model_dump(mode="json")

    pref = AssertionKey(subject="user", predicate="prefers_indentation", value="tabs").model_dump()
    events = [ev("pref", t["pref"], "user", "chat", "I prefer tabs for indentation."),
              ev("fix", t["fix"], "user", "correction", "Actually I prefer four spaces, not tabs."),
              ev("test", t["test"], "tool", "tool_run", "python -m pytest -q (cwd: demo project root) -> exit 0, "
                                                       "12 passed")]
    memories = [
        mem("pref", t["pref"], "semantic", "The user prefers tabs for indentation.", "user_asserted", "user", "chat",
            "pref", version=2, lifecycle="superseded", assertion=pref,
            revision={"superseded_by": str(demo_id("memory:fix")), "kind": "correction"}),
        mem("fix", t["fix"], "semantic", "The user prefers four spaces for indentation.", "user_asserted", "user",
            "correction", "fix", assertion={**pref, "value": "four spaces"}, sources=["pref"],
            revision={"supersedes": [str(demo_id("memory:pref"))], "kind": "correction"}),
        mem("test", t["test"], "episodic", "Ran the demo project's tests from its root: exit 0, 12 passed.",
            "tool_verified", "tool", "tool_run", "test", evidence="receipt demo-rcpt-0001 (exit 0)"),
        mem("procedure", t["test"], "procedural", "Procedure (candidate): run the tests from the project root, where "
            "pyproject.toml is.", "inferred", "system", "learning", None, lifecycle="candidate", sources=["test"],
            tags=["procedure", "state:candidate"], confidence=0.5),
        mem("dream", t["dream"], "semantic", "Hypothesis (dream): caching query embeddings might cut retrieval p95. "
            "Not observed; needs a benchmark.", "hypothetical", "system", "dream", None, lifecycle="candidate",
            sources=["test"], attribution={"mode": "hypothetical", "about": "assistant"}, tags=["dream"],
            confidence=0.3),
    ]
    tomb = [{"id": str(demo_id("memory:deleted")), "namespace": ns, "record_type": "memory", "kind": "semantic",
             "last_version": 1, "deleted_at": t["del"].isoformat()}]

    def goal(name, version, status, desc, **kw):
        return Goal.model_validate({
            "id": str(demo_id("goal:" + name)), "version": version, "description": desc, "owner": "user",
            "namespace": ns, "scope": "project", "authorization": Authorization.pending if name == "ship" else
            Authorization.not_required, "priority": 0.5, "success_criteria": [f"{desc}: done and checked"],
            "status": status, "created_at": t["fix"].isoformat(), "updated_at": (t["test"] if version > 1 else
                                                                                 t["fix"]).isoformat(), **kw,
        }).model_dump(mode="json")
    readme = {"parent_id": str(demo_id("goal:ship"))}
    goals = [goal("ship", 1, GoalStatus.proposed, "Ship version 1 of the demo project",
                  child_ids=[str(demo_id("goal:readme"))]),
             goal("readme", 2, GoalStatus.succeeded, "Write the demo project's README", **readme)]
    history = [goal("readme", 1, GoalStatus.active, "Write the demo project's README", **readme)]
    return ExportDoc.model_validate({
        "format": FORMAT, "format_version": FORMAT_VERSION, "exported_at": now.isoformat(), "source_namespace": ns,
        "app_version": __version__, "memories": memories, "events": events, "goals": goals, "goal_versions": history,
        "tombstones": tomb, "not_included": ["synthetic demonstration data: no ledger, learning or self state"],
    }).model_dump(mode="json")


__all__ = ["FORMAT", "FORMAT_VERSION", "READS", "AliasDoc", "ExportDoc", "demo_bundle", "demo_id", "export", "parse", "plan", "remap",
           "referenced_ids", "run"]
