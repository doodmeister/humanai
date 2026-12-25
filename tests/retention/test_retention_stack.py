"""WP-12 integration on an isolated native install: real Neo4j (writes through the capture door), real LanceDB, real
local embeddings, real retrieval; a controlled clock crosses the SPEC 5.1 boundaries. No mocks. Run from PowerShell.
Test order matters only in that every run covers the whole graph; each test asserts on its own namespace."""
import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from humanai.capture import CaptureService, Statement
from humanai.contracts import (Access, AssertionKey, Authorization, EpistemicStatus, Goal, GoalStatus, Lifecycle, MemoryKind,
                               Revision, Scope, SourceActor)
from humanai.embedding import shared
from humanai.graph import GraphStore, NotFound, Protected, VersionConflict
from humanai.retention import RetentionService, activation
from humanai.retrieval import Query, RetrievalService, View
from humanai.settings import load
from humanai.vector import VectorIndex

pytestmark = pytest.mark.integration
T0 = datetime.now(timezone.utc)
DAY = timedelta(days=1)


@pytest.fixture(scope="module")
def stores(root):
    s, layout = load(root)
    with GraphStore.open(s, layout) as g:
        emb = shared(s, layout)
        idx = VectorIndex.open_current(s, layout, emb.version, emb.dim)
        cap = CaptureService(s, g, idx, emb)
        rt = RetrievalService(s, g, idx, emb, capture=cap)
        yield SimpleNamespace(s=s, layout=layout, g=g, emb=emb, cap=cap, rt=rt)
        rt.close()


@pytest.fixture
def e(stores):
    clock = SimpleNamespace(now=T0)
    ret = RetentionService(stores.s, stores.layout, stores.cap, clock=lambda: clock.now)
    return SimpleNamespace(**vars(stores), clock=clock, ret=ret, ns=f"ret-{uuid.uuid4().hex[:8]}")


def remember(e, text, kind=MemoryKind.episodic, importance=0.3, **kw) -> str:
    ack = e.cap.remember(e.ns, Statement(content=text, scope=Scope.project, occurred_at=T0, kind=kind,
                                         importance=importance, **kw), uuid.uuid4().hex)
    assert ack.committed, ack
    return ack.memory_id


def get(e, mid):
    return e.g.get_memory(e.ns, list(Scope), mid)


def derive(e, sources: list[str], text: str) -> str:
    """A derived summary as WP-16 will write it: generated_summary, DERIVED_FROM its sources (test fixture)."""
    base = get(e, sources[0])
    rec = base.model_copy(update={
        "id": uuid.uuid4(), "record_version": 1, "kind": MemoryKind.semantic, "content": text, "assertion": None,
        "epistemic_status": EpistemicStatus.generated_summary, "lifecycle": Lifecycle.active, "revision": Revision(),
        "provenance": base.provenance.model_copy(update={"source_actor": SourceActor.assistant, "source_type": "summary",
                                                         "source_memory_ids": [UUID(x) for x in sources]}),
        "access": Access(access_count=0), "retention": base.retention.model_copy(update={"protected": False})})
    e.g.create_memory(rec)
    e.cap._index_now([str(rec.id)], e.ns)
    return str(rec.id)


def goal(e, refs: list[str]) -> Goal:
    g = Goal(id=uuid.uuid4(), version=1, description="use the vendor quote", owner="user", namespace=e.ns,
             scope=Scope.project, source_refs=refs, authorization=Authorization.granted, priority=0.5,
             success_criteria=["quote used"], status=GoalStatus.active, created_at=T0, updated_at=T0)
    e.cap.commit_goal(g, None)
    return g


def found(e, text: str) -> set[str]:
    res = e.rt.search(Query(text, View(e.ns, (Scope.project,))))
    return {str(h.record.id) for h in res.hits}


def test_controlled_clock_crosses_retention_boundaries_with_protections(e):
    low = remember(e, "we tried the blue staging server once")
    pinned = remember(e, "the night the build farm caught fire")
    e.cap.pin(e.ns, list(Scope), pinned, True, 1, "pin")
    c1 = remember(e, "the demo is on friday", assertion=AssertionKey(subject="demo", predicate="day", value="friday"))
    c2 = remember(e, "the demo is on monday", assertion=AssertionKey(subject="demo", predicate="day", value="monday"))
    due = remember(e, "send the quarterly report to Ana", kind=MemoryKind.prospective, valid_from=T0 + 200 * DAY)
    dep = remember(e, "the vendor quote arrived")
    goal(e, [dep])
    src = remember(e, "observed the cache warm-up stall")
    derive(e, [src], "summary: cache warm-up stalls happen")
    race = remember(e, "a low-value episode a goal grabs after the plan")
    ours = [low, pinned, c1, c2, due, dep, src, race]
    assert get(e, c1).lifecycle == get(e, c2).lifecycle == Lifecycle.disputed

    e.clock.now = T0 + 30 * DAY  # one half-life: activation 0.5, nothing leaves recall
    plan = {d.id: d for d in e.ret.dry_run(namespace=e.ns)}
    assert plan[low].action == "keep" and plan[low].reason.startswith("activation 0.5 >=")

    e.clock.now = T0 + 90 * DAY  # three half-lives: activation 0.125 < 0.25
    versions = {i: get(e, i).record_version for i in ours}
    plan = {d.id: d for d in e.ret.dry_run(namespace=e.ns)}
    assert plan[low].action == plan[race].action == "archive" and "activation 0.125 < 0.25" in plan[low].reason
    assert plan[pinned].reason == "protected: user-pinned"
    assert "unresolved contradiction" in plan[c1].reason and "unresolved contradiction" in plan[c2].reason
    assert "active commitment" in plan[due].reason
    assert "dependency of open goal" in plan[dep].reason
    assert "supporting evidence of an open record" in plan[src].reason
    assert {i: get(e, i).record_version for i in ours} == versions  # the dry run committed nothing

    # protection is rechecked against current canonical state in the commit transaction
    goal(e, [race])
    with pytest.raises(Protected) as ex:
        e.cap.archive(e.ns, race, plan[race].version, plan[race].reason, "race")
    assert any("dependency of open goal" in r for r in ex.value.rules)

    assert found(e, "blue staging server") >= {low}
    e.ret.run_to_end()
    arch = get(e, low)
    assert arch.lifecycle == Lifecycle.archived and arch.record_version == versions[low] + 1
    assert arch.retention.policy.startswith("archived: activation 0.125")
    assert arch.content == "we tried the blue staging server once"  # history kept, only the lifecycle changed
    for i in ours[1:]:
        assert get(e, i).record_version == versions[i], i  # every protected item untouched
    assert low not in found(e, "blue staging server")  # out of normal recall, still inspectable by id

    ack = e.cap.delete(e.ns, pinned, "delete-pinned")  # explicit deletion overrides pinning
    assert ack.committed and get(e, pinned) is None and e.g.is_tombstoned(pinned)


def test_recall_updates_access_but_never_confidence_or_support(e):
    x = remember(e, "the user's favourite editor is helix", kind=MemoryKind.semantic, importance=0.5)
    before = get(e, x)
    q = "count {MATCH (m:Memory {id: $id})-[r]-() RETURN r}"
    rels = e.g.driver.execute_query(f"RETURN {q} AS n", {"id": x}, database_=e.g.database).records[0]["n"]
    events = e.g.driver.execute_query("MATCH (v:Event {namespace: $ns}) RETURN count(v) AS n", {"ns": e.ns},
                                      database_=e.g.database).records[0]["n"]
    view = View(e.ns, (Scope.project,))
    for _ in range(5):
        pkt = e.rt.context(Query("which editor does the user like?", view))
        ids = [str(i.memory_id) for i in pkt.items]
        assert x in ids
        e.cap.record_access([e.ns], ids)
    after = get(e, x)
    assert after.access.access_count == before.access.access_count + 5 and after.access.last_access is not None
    assert (after.confidence, after.epistemic_status, after.record_version, after.provenance) == \
        (before.confidence, before.epistemic_status, before.record_version, before.provenance)
    assert e.g.driver.execute_query(f"RETURN {q} AS n", {"id": x}, database_=e.g.database).records[0]["n"] == rels
    assert e.g.driver.execute_query("MATCH (v:Event {namespace: $ns}) RETURN count(v) AS n", {"ns": e.ns},
                                    database_=e.g.database).records[0]["n"] == events
    later = T0 + 60 * DAY
    half = e.s.retention.episode_half_life_days
    assert activation(after, later, half) >= activation(before, later, half)  # recall refreshes activation only


def test_correction_and_deletion_mark_derivatives_stale(e):
    src = remember(e, "the deploy took 40 minutes", importance=0.8,
                   assertion=AssertionKey(subject="deploy", predicate="duration", value="40 minutes"))
    d1 = derive(e, [src], "summary: deploys are slow, about 40 minutes")
    d2 = derive(e, [d1], "chapter: the slow deploy era")
    assert {d1, d2} <= found(e, "slow deploys")
    corr = e.cap.correct(e.ns, [Scope.project], src, "the deploy took 4 minutes", 1, "fix-deploy", value="4 minutes")
    for d in (d1, d2):
        r = get(e, d)
        assert r.lifecycle == Lifecycle.candidate and "stale" in r.tags and f"stale:corrected:{src}" in r.tags, r
    assert get(e, corr.memory_id).lifecycle == Lifecycle.active  # the correction itself is not stale
    assert not ({d1, d2} & found(e, "slow deploys"))  # stale claims leave normal recall

    s2 = remember(e, "the office plant is a fern", importance=0.8)
    d3 = derive(e, [s2], "summary: there is a fern in the office")
    e.cap.delete(e.ns, s2, "delete-fern")
    r = get(e, d3)
    assert r.lifecycle == Lifecycle.candidate and f"stale:deleted:{s2}" in r.tags
    assert d3 not in found(e, "fern in the office")


def test_raw_traces_expire_after_window_keeping_metadata(e):
    text = "raw chat line: lunch with the platform team at noon"
    ev = e.cap.capture_event(e.ns, Scope.project, text, SourceActor.user, "chat", T0, uuid.uuid4().hex).event_id
    keep = remember(e, "pin this conversation forever")
    e.cap.pin(e.ns, list(Scope), keep, True, 1, "pin-keep")
    keep_ev = str(get(e, keep).provenance.source_event_ids[0])

    e.clock.now = T0 + 29 * DAY
    e.ret.run_to_end()
    assert e.g.get_event(e.ns, ev)["content"] == text  # inside the 30-day window

    e.clock.now = T0 + 31 * DAY
    old_log, new_log = e.layout.logs / "diag-old.log.1", e.layout.logs / "diag-new.log.1"
    for f, age in ((old_log, 15), (new_log, 13)):  # diagnostic logs: 14-day window
        f.write_text("diagnostic", encoding="utf-8")
        ts = (e.clock.now - age * DAY).timestamp()
        os.utime(f, (ts, ts))
    live_log = e.layout.logs / "daemon.log"  # quiet for longer than the window, but still being written to
    live_log.write_text("diagnostic", encoding="utf-8")
    os.utime(live_log, (0, 0))
    out = e.ret.run_to_end()
    assert live_log.exists()
    assert not old_log.exists() and new_log.exists() and out["counts"]["logs_removed"] >= 1
    gone = e.g.get_event(e.ns, ev)
    assert gone.get("content") is None and gone["content_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert gone["source_type"] == "chat" and gone["occurred_at"] and gone["purge_reason"].startswith("raw trace older")
    assert e.g.get_event(e.ns, keep_ev)["content"] == "pin this conversation forever"  # supports a pinned memory
    assert any(d["id"] == keep_ev and d["reason"].startswith("protected at commit") for d in out["decisions"])


def test_interrupted_run_resumes_from_its_durable_cursor(e):
    ids = [remember(e, f"forgettable episode number {i}") for i in range(5)]
    s2 = e.s.model_copy(update={"retention": e.s.retention.model_copy(update={"batch_size": 2})})
    now = lambda: T0 + 90 * DAY  # noqa: E731
    commits = []

    def crash(dec):
        commits.append(dec.id)
        if len(commits) == 3:  # past the first batch of 2 whatever the id order, so a cursor exists
            raise RuntimeError("simulated crash after a commit")
    with pytest.raises(RuntimeError):
        RetentionService(s2, e.layout, e.cap, clock=now, after_commit=crash).run_to_end()
    interrupted = RetentionService(s2, e.layout, e.cap).state()["run"]
    assert interrupted and interrupted["phase"] == "memories"

    resumed = RetentionService(s2, e.layout, e.cap, clock=now)  # a fresh process: only the cursor file carries over
    out = resumed.run_to_end()
    assert out["phase"] == "done" and resumed.state()["last_run"]["id"] == interrupted["id"]
    for i in ids:
        r = get(e, i)
        assert r.lifecycle == Lifecycle.archived and r.record_version == 2, (i, r.record_version)  # once, none missed


def test_archived_note_can_be_brought_back_and_stays(e):
    x = remember(e, "the staging password rotates on the first of the month")
    e.clock.now = T0 + 90 * DAY
    e.ret.run_to_end()
    assert get(e, x).lifecycle == Lifecycle.archived and x not in found(e, "staging password rotation")
    listed = [r for r in e.cap.archived(e.ns, list(Scope), 10)]
    assert [str(r.id) for r in listed] == [x] and listed[0].retention.policy.startswith("archived: activation")

    with pytest.raises(VersionConflict):
        e.cap.unarchive(e.ns, list(Scope), x, 1, "stale", at=e.clock.now)
    with pytest.raises(NotFound):
        e.cap.unarchive("another-namespace", list(Scope), x, 2, "foreign", at=e.clock.now)
    ack = e.cap.unarchive(e.ns, list(Scope), x, 2, "back", at=e.clock.now)
    again = e.cap.unarchive(e.ns, list(Scope), x, 2, "back", at=e.clock.now)  # a retried request
    assert (ack.resolution, ack.version, again.resolution) == ("unarchived", 3, "replayed")
    r = get(e, x)
    assert r.lifecycle == Lifecycle.active and r.retention.policy is None and r.record_version == 3
    assert r.content == "the staging password rotates on the first of the month"
    assert x in found(e, "staging password rotation") and e.cap.archived(e.ns, list(Scope), 10) == []
    e.clock.now += 30 * DAY  # its age restarts: the next runs leave it alone
    e.ret.run_to_end()
    assert get(e, x).lifecycle == Lifecycle.active
    with pytest.raises(Protected):
        e.cap.unarchive(e.ns, list(Scope), x, 3, "not-archived", at=e.clock.now)


def test_an_archived_assertion_does_not_come_back_over_a_newer_one(e):
    old = remember(e, "the api port is 8000", assertion=AssertionKey(subject="api", predicate="port", value="8000"))
    e.clock.now = T0 + 90 * DAY
    e.ret.run_to_end()
    assert get(e, old).lifecycle == Lifecycle.archived
    new = remember(e, "the api port is 9000", assertion=AssertionKey(subject="api", predicate="port", value="9000"))
    with pytest.raises(Protected, match=new):
        e.cap.unarchive(e.ns, list(Scope), old, 2, "over", at=e.clock.now)
    assert get(e, old).lifecycle == Lifecycle.archived and get(e, new).lifecycle == Lifecycle.active


def test_forecast_shows_a_later_day_without_moving_the_clock(e):
    x = remember(e, "a passing remark about the weather")
    assert {d.id: d.action for d in e.ret.dry_run(namespace=e.ns)}[x] == "keep"
    assert {d.id: d.action for d in e.ret.dry_run(namespace=e.ns, days_ahead=61)}[x] == "archive"
    assert get(e, x).record_version == 1
