"""WP-03 exit: canonical graph store on a real, isolated, app-owned native Neo4j (SPEC 4, 11.1).

The instance lives under a temp root containing a space and runs on a free loopback port; it is
installed and started through the real CLI and stopped with `off` at the end. No mocks.
"""
import hashlib
import os
import socket
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from humanai.contracts import Goal, MemoryRecord
from humanai.graph import (LATEST, GraphError, GraphStore, GraphUnavailable, NotFound, Resurrection,
                           SourceUnavailable, VersionConflict, migrate, schema_report)
from humanai.settings import load

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout + r.stderr


@pytest.fixture(scope="module")
def root(tmp_path_factory) -> Path:
    r = tmp_path_factory.getbasetemp() / "graph root"
    (r / "config").mkdir(parents=True)
    lines = ["[neo4j]", f"bolt_port = {free_port()}", 'checkpoint_interval = "2s"']  # WP-33: seen within the test
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:  # `off` even when setup fails half-way, so no owned Neo4j outlives the test
        code, out = cli(r, "install")
        assert code == 0, out
        code, out = cli(r, "start", "--neo4j-only")  # the store is driven in-process: no daemon
        assert code == 0, out
        yield r
    finally:
        cli(r, "off", timeout=180)


@pytest.fixture(scope="module")
def store(root):
    s, layout = load(root)
    st = GraphStore.open(s, layout)
    yield st
    st.close()


def ns() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


def memory(namespace: str, **kw) -> MemoryRecord:
    d = dict(id=uuid.uuid4(), record_version=1, namespace=namespace, scope="user", kind="semantic",
             content="User prefers tabs.", event_time=NOW, recorded_time=NOW,
             provenance={"source_actor": "user", "source_type": "chat"}, epistemic_status="user_asserted",
             confidence=0.9, importance=0.5, salience=0.5, access={"access_count": 0}, lifecycle="active",
             revision={}, indexing={"content_version": 1, "status": "pending"},
             retention={"sensitivity": "normal", "protected": False}, attribution={"mode": "direct"})
    d.update(kw)
    return MemoryRecord(**d)


def count(store: GraphStore, q: str, **p) -> int:
    return store.driver.execute_query(q, p, database_=store.database).records[0][0]


def test_migration_is_idempotent(store):
    assert store.applied_migrations in (list(range(1, LATEST + 1)), [])  # all applied on first open of this fresh instance
    before = schema_report(store.driver, store.database)
    assert before == (LATEST, set(), set())
    assert migrate(store.driver, store.database) == []
    assert migrate(store.driver, store.database) == []
    assert schema_report(store.driver, store.database) == before
    assert count(store, "MATCH (c:OutboxCounter) RETURN count(c)") == 1


def test_write_and_outbox_are_atomic(store):
    n = ns()
    rec = memory(n)
    w = store.create_memory(rec)
    assert w.version == 1 and w.outbox_seq is not None
    ev = [e for e in store.pending_outbox(10_000) if e.record_id == str(rec.id)]
    assert [(e.op, e.version, e.seq) for e in ev] == [("upsert", 1, w.outbox_seq)]
    assert store.get_memory(n, ["user"], rec.id) == rec

    # force the outbox insert to violate its unique seq: the whole transaction, record included, rolls back
    nxt = count(store, "MATCH (c:OutboxCounter {id: 1}) RETURN c.seq") + 1
    store.driver.execute_query("CREATE (:Outbox {seq: $s, event_id: 'blocker', acked: true})", {"s": nxt},
                               database_=store.database)
    try:
        doomed = memory(n)
        with pytest.raises(GraphError, match="constraint"):
            store.create_memory(doomed)
        assert store.get_memory(n, ["user"], doomed.id) is None
        assert count(store, "MATCH (o:Outbox {record_id: $id}) RETURN count(o)", id=str(doomed.id)) == 0
        assert count(store, "MATCH (c:OutboxCounter {id: 1}) RETURN c.seq") == nxt - 1
    finally:
        store.driver.execute_query("MATCH (o:Outbox {event_id: 'blocker'}) DELETE o", database_=store.database)


def test_stale_expected_version_conflicts(store):
    n = ns()
    rec = memory(n)
    store.create_memory(rec)
    w = store.update_memory(rec.model_copy(update={"content": "User prefers spaces."}), expected_version=1)
    assert w.version == 2
    with pytest.raises(VersionConflict) as e:
        store.update_memory(rec.model_copy(update={"content": "stale"}), expected_version=1)
    assert e.value.current_version == 2
    got = store.get_memory(n, ["user"], rec.id)
    assert (got.record_version, got.content) == (2, "User prefers spaces.")
    with pytest.raises(VersionConflict) as e:
        store.create_memory(rec)
    assert e.value.current_version == 2


def test_concurrent_updates_one_winner(store):
    n = ns()
    rec = memory(n)
    store.create_memory(rec)

    def attempt(i):
        try:
            return store.update_memory(rec.model_copy(update={"content": f"v{i}"}), expected_version=1)
        except VersionConflict as e:
            return e

    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(attempt, range(8)))
    wins = [r for r in results if not isinstance(r, VersionConflict)]
    assert len(wins) == 1 and wins[0].version == 2
    assert all(r.current_version == 2 for r in results if isinstance(r, VersionConflict))
    assert count(store, "MATCH (o:Outbox {record_id: $id}) RETURN count(o)", id=str(rec.id)) == 2
    seqs = [e.seq for e in store.pending_outbox(100_000)]
    assert len(seqs) == len(set(seqs))


def test_idempotency_key_replays_original_result(store):
    n = ns()
    first = memory(n)
    w1 = store.create_memory(first, idempotency_key="k1")
    retry = memory(n)  # a client retry may carry a fresh record id; the key decides
    w2 = store.create_memory(retry, idempotency_key="k1")
    assert w2.replayed and (w2.record_id, w2.version, w2.outbox_seq) == (w1.record_id, w1.version, w1.outbox_seq)
    assert store.get_memory(n, ["user"], retry.id) is None
    assert count(store, "MATCH (m:Memory {namespace: $n}) RETURN count(m)", n=n) == 1
    # same key in another namespace is a different key
    assert not store.create_memory(memory(ns()), idempotency_key="k1").replayed

    # concurrent callers with one key: exactly one record and one outbox event
    recs = [memory(n) for _ in range(6)]
    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(lambda r: store.create_memory(r, idempotency_key="k2"), recs))
    assert len({r.record_id for r in results}) == 1 and sum(not r.replayed for r in results) == 1
    assert count(store, "MATCH (o:Outbox {record_id: $id}) RETURN count(o)", id=results[0].record_id) == 1


def test_same_key_and_id_committed_between_key_check_and_write_replays(store, monkeypatch):
    """Incident (WP-19 clean-replay gate, decisions.md #40): capture derives the record id from the event, so two
    concurrent publications of one outcome carry the same key AND id. When the other writer commits after this
    transaction's key check but before its existence check, the write must replay, not raise VersionConflict."""
    n = ns()
    rec = memory(n)
    real, fired = GraphStore._tombstoned, []

    def winner_commits_now(tx, rid):  # runs inside the loser's transaction, after its key check
        if not fired:
            fired.append(1)
            store.create_memory(rec, idempotency_key="k-race")  # another session: commits first
        return real(tx, rid)
    monkeypatch.setattr(GraphStore, "_tombstoned", staticmethod(winner_commits_now))
    w = store.create_memory(rec, idempotency_key="k-race")
    assert fired and w.replayed and w.record_id == str(rec.id)
    assert count(store, "MATCH (o:Outbox {record_id: $id}) RETURN count(o)", id=str(rec.id)) == 1


def test_namespace_and_scope_filtering(store):
    n = ns()
    rec = memory(n, scope="project")
    store.create_memory(rec)
    assert store.get_memory(n, ["project"], rec.id) == rec
    assert store.get_memory(n, ["user", "session"], rec.id) is None
    assert store.get_memory(ns(), ["project"], rec.id) is None
    with pytest.raises(NotFound):
        store.update_memory(rec.model_copy(update={"namespace": "other"}), expected_version=1)


def test_relations_stay_inside_namespace(store):
    n, other = ns(), ns()
    foreign = memory(other)
    store.create_memory(foreign)
    old = memory(n)
    store.create_memory(old)
    new = memory(n, entity_refs=["tabs"], revision={"supersedes": [old.id, foreign.id]})
    store.create_memory(new)
    assert count(store, "MATCH (:Memory {id: $a})-[:SUPERSEDES]->(x) RETURN count(x)", a=str(new.id)) == 1
    assert count(store, "MATCH (:Memory {id: $a})-[:ABOUT]->(e:Entity {namespace: $n}) RETURN count(e)",
                 a=str(new.id), n=n) == 1
    assert count(store, "MATCH (m:Memory {id: $a}) RETURN size(labels(m))", a=str(new.id)) == 2  # Memory + Assertion


def test_delete_leaves_content_free_tombstone(store):
    n = ns()
    rec = memory(n, content="secret thing")
    store.create_memory(rec)
    w = store.delete_memory(n, rec.id)
    assert w.version == 2
    assert store.get_memory(n, ["user"], rec.id) is None and store.is_tombstoned(rec.id)
    props = store.driver.execute_query("MATCH (t:Tombstone {id: $id}) RETURN properties(t) AS p", {"id": str(rec.id)},
                                       database_=store.database).records[0]["p"]
    assert "secret thing" not in str(props) and "content" not in props and "doc" not in props
    assert [(e.op, e.version) for e in store.pending_outbox(100_000) if e.record_id == str(rec.id)] == \
        [("upsert", 1), ("delete", 2)]
    with pytest.raises(Resurrection):
        store.create_memory(rec)
    with pytest.raises(NotFound):
        store.update_memory(rec, expected_version=1)


def test_goal_versions_and_links(store):
    n = ns()
    base = dict(version=1, description="d", owner="user", namespace=n, scope="project", authorization="granted",
                priority=0.5, success_criteria=["ok"], status="active", created_at=NOW, updated_at=NOW)
    dep = Goal(id=uuid.uuid4(), **base)
    g = Goal(id=uuid.uuid4(), depends_on=[dep.id], **base)
    store.upsert_goal(dep)
    assert store.upsert_goal(g).version == 1
    with pytest.raises(VersionConflict):
        store.upsert_goal(g)
    assert store.upsert_goal(g.model_copy(update={"status": "blocked"}), expected_version=1).version == 2
    with pytest.raises(VersionConflict) as e:
        store.upsert_goal(g, expected_version=1)
    assert e.value.current_version == 2
    assert store.get_goal(n, ["project"], g.id).status == "blocked"
    assert store.get_goal(n, ["user"], g.id) is None
    assert count(store, "MATCH (:Goal {id: $a})-[:DEPENDS_ON]->(:Goal {id: $b}) RETURN count(*)",
                 a=str(g.id), b=str(dep.id)) == 1


def test_source_event_and_ack(store):
    n = ns()
    eid = uuid.uuid4()
    w = store.record_event(n, "session", eid, NOW, "user", "chat", "hello", idempotency_key="e1")
    assert w.outbox_seq is None
    assert store.record_event(n, "session", uuid.uuid4(), NOW, "user", "chat", "hello", idempotency_key="e1").replayed
    rec = memory(n, provenance={"source_actor": "user", "source_type": "chat", "source_event_ids": [eid]})
    store.create_memory(rec)
    assert count(store, "MATCH (:Memory {id: $a})-[:SUPPORTED_BY]->(:Event {id: $e}) RETURN count(*)",
                 a=str(rec.id), e=str(eid)) == 1
    mine = [e.seq for e in store.pending_outbox(100_000) if e.namespace == n]
    assert store.ack_outbox(mine) == len(mine) == 1
    assert store.ack_outbox(mine) == 0
    assert not [e for e in store.pending_outbox(100_000) if e.namespace == n]


def test_batch_and_iteration_reads(store):
    """Read-only methods added for the WP-04 projector and reindex."""
    n = ns()
    recs = [memory(n, scope="user"), memory(n, scope="project"), memory(n, scope="user")]
    for r in recs:
        store.create_memory(r)
    got = store.get_memories(n, ["user"], [r.id for r in recs] + [uuid.uuid4()])
    assert set(got) == {str(recs[0].id), str(recs[2].id)} and got[str(recs[0].id)] == recs[0]
    assert store.get_memories(ns(), ["user", "project"], [r.id for r in recs]) == {}
    seen = [r.id for r in store.iter_memories(page=2)]
    assert len(seen) == len(set(seen)) == store.memory_count() and {r.id for r in recs} <= set(seen)
    assert store.outbox_pending_count() == len(store.pending_outbox(1_000_000))


# ---------- WP-35 (decisions.md #81): bugs planted by the 2026-12 review that no test caught ----------

def test_a_memory_is_refused_when_its_source_text_is_gone_or_changed(store):
    n, eid = ns(), uuid.uuid4()
    store.record_event(n, "user", eid, NOW, "user", "chat", "I moved to Lisbon.")
    said, other = (hashlib.sha256(x).hexdigest() for x in (b"I moved to Lisbon.", b"I moved to Porto."))
    src = {"source_actor": "user", "source_type": "chat", "source_event_ids": [eid]}
    changed, good, late = (memory(n, provenance=src) for _ in range(3))
    with pytest.raises(SourceUnavailable):
        store.create_memory(changed, source_sha256=other)
    assert store.create_memory(good, source_sha256=said).version == 1
    store.expire_event(n, str(eid), "test", idempotency_key=f"x{eid}")
    with pytest.raises(SourceUnavailable):
        store.create_memory(late, source_sha256=said)
    assert set(store.get_memories(n, ["user"], [r.id for r in (changed, good, late)])) == {str(good.id)}


def test_a_new_version_is_linked_to_the_one_it_replaces(store):
    n = ns()
    old = memory(n)
    store.create_memory(old)
    new = memory(n, content="User prefers spaces.", revision={"supersedes": [old.id], "kind": "correction"})
    closed = MemoryRecord(**{**old.model_dump(), "lifecycle": "superseded",
                             "revision": {"superseded_by": new.id, "kind": "correction"}})
    store.commit_memories(n, [new], [(closed, 1)])
    assert count(store, "MATCH (:Memory {id: $a})-[:SUPERSEDES]->(:Memory {id: $b}) RETURN count(*)",
                 a=str(new.id), b=str(old.id)) == 1


def test_only_events_acknowledged_before_the_cutoff_are_compacted(store):
    n = ns()
    first, second, waiting = memory(n), memory(n), memory(n)
    for r in (first, second):
        store.create_memory(r)
        store.ack_outbox([e.seq for e in store.pending_outbox(100_000) if e.record_id == str(r.id)])
    store.create_memory(waiting)
    cutoff = datetime.fromisoformat(store.driver.execute_query(
        "MATCH (o:Outbox {record_id: $id}) RETURN o.acked_at AS t", {"id": str(second.id)},
        database_=store.database).records[0]["t"])
    store.compact_outbox(cutoff, 100_000)
    left = {r["id"] for r in store.driver.execute_query(
        "MATCH (o:Outbox {namespace: $n}) RETURN o.record_id AS id", {"n": n}, database_=store.database).records}
    assert left == {str(second.id), str(waiting.id)}


def test_records_of_a_name_are_open_direct_and_about_that_name(store):
    n = ns()

    def about(who, **kw):
        r = memory(n, content=f"{who} lives in Lima.", assertion={"subject": who, "predicate": "lives_in",
                                                                  "value": "Lima"}, **kw)
        store.create_memory(r)
        return r.id
    ana = about("person:ana")
    about("person:ben")
    about("person:ana", lifecycle="superseded", revision={"superseded_by": ana, "kind": "correction"})
    about("person:ana", attribution={"mode": "quoted", "speaker": "Ben", "about": "person:ana"})
    store.create_memory(memory(n))  # most real notes: no structured value at all
    assert [r.id for r in store.subject_records(n, "user", ["Person:Ana"])] == [ana]


def test_an_import_writes_an_event_once_and_never_a_deleted_one(store):
    n = ns()
    kept, deleted = str(uuid.uuid4()), str(uuid.uuid4())
    store.ensure_tombstone({"id": deleted, "namespace": n, "record_type": "event"})
    events = [{"id": i, "scope": "user", "occurred_at": NOW.isoformat(), "recorded_at": NOW.isoformat(),
               "source_actor": "user", "source_type": "chat", "content": "hello"} for i in (kept, deleted)]
    assert store.import_records(n, [], events, [], [])["event"] == [kept]
    assert not store.import_records(n, [], events, [], []).get("event")  # the same import again
    assert count(store, "MATCH (e:Event {namespace: $n}) RETURN count(e)", n=n) == 1


# ---------- WP-33: the text of a deleted memory leaves the database files ----------

def files_with(folder: Path, text: str) -> list[str]:
    """Files holding `text` in any letter case (the full-text index stores lower case) or Java's UTF-16."""
    want = [text.lower().encode(), text.lower().encode("utf-16-le"), text.lower().encode("utf-16-be")]
    out = []
    for p in folder.rglob("*"):
        if not p.is_file():
            continue
        try:
            b = p.read_bytes().lower()
        except FileNotFoundError:  # removed meanwhile
            continue
        except PermissionError:  # Windows refuses to read a held lock file; any other unreadable file is a failure
            assert p.name in ("store_lock", "database_lock", "write.lock"), f"cannot check {p}"
            continue
        out += [str(p.relative_to(folder))] if any(w in b for w in want) else []
    return out


def test_deleted_text_leaves_every_database_file(root, store):
    import time
    n, mark = ns(), f"ZEBRA{uuid.uuid4().hex}"
    ev = str(uuid.uuid4())
    store.record_event(n, "user", ev, NOW, "user", "chat", f"The user said the alarm code is {mark}")
    kept = memory(n, content="The kettle is blue.", entity_refs=["kettle"])
    gone = memory(n, content=f"The alarm code is {mark}.", entity_refs=["kettle", f"alarm {mark}"],
                  provenance={"source_actor": "user", "source_type": "chat", "source_event_ids": [ev]})
    store.create_memory(kept)
    store.create_memory(gone)
    before = store.last_text_removal()
    store.delete_memory(n, str(gone.id))
    assert store.last_text_removal() > (before or ""), "a delete must ask for a purge"
    data = root / "data" / "neo4j"
    time.sleep(4)  # a checkpoint: what is left now is left for good
    assert files_with(data, mark), "a delete alone already removes the text: this test proves nothing"
    store.scrub(2 * 2**20, 3)
    end = time.monotonic() + 40
    while (left := files_with(data, mark)) and time.monotonic() < end:
        time.sleep(1)
    assert left == []
    assert [r.id for r, _ in store.fulltext([[n, "user"]], ["kettle"], ["active"], 5)] == [kept.id]
    rows = store.driver.execute_query("MATCH (e:Entity {namespace: $n}) RETURN e.name AS name", n=n).records
    assert [r["name"] for r in rows] == ["kettle"]
    assert store.driver.execute_query("MATCH (f:Filler) RETURN count(f) AS c").records[0]["c"] == 0


def test_deleted_text_behind_a_shorter_value_goes_too(root, store):
    """WP-34: a freed block taken over by a shorter value keeps the end of the old text behind it."""
    import time
    n, mark = ns(), f"ZEBRA{uuid.uuid4().hex}"
    gone = memory(n, content=" ".join([mark] * 200))
    store.create_memory(gone)
    store.delete_memory(n, str(gone.id))
    time.sleep(3)  # Neo4j hands freed space out again after a moment
    kept = [memory(n, content=f"The kettle number {i} is a very blue one, so blue.") for i in range(60)]
    for r in kept:
        store.create_memory(r, idempotency_key=f"kettle-key-that-takes-a-block-{r.id}")
    before = [r.model_dump_json() for r in store.get_memories(n, ["user"], [str(r.id) for r in kept]).values()]
    data = root / "data" / "neo4j"
    store.scrub(2 * 2**20, 3)
    end = time.monotonic() + 40
    while (left := files_with(data, mark)) and time.monotonic() < end:
        time.sleep(1)
    assert left == []
    after = [r.model_dump_json() for r in store.get_memories(n, ["user"], [str(r.id) for r in kept]).values()]
    assert after == before and len(after) == 60
    assert len(store.fulltext([[n, "user"]], ["kettle"], ["active"], 100)) == 60


def test_writes_during_a_scrub_are_kept(store):
    n = ns()
    recs = [memory(n, content=f"The heron number {i} stands.") for i in range(8)]
    for r in recs:
        store.create_memory(r)
    stop = False

    def write(r):
        v = 1
        while not stop:
            store.update_memory(r.model_copy(update={"content": f"The heron stands, version {v + 1}."}), v)
            v += 1
        return v
    with ThreadPoolExecutor(4) as ex:
        writers = [ex.submit(write, r) for r in recs[:4]]
        try:
            for _ in range(3):
                store.scrub(2**20, 0)
        finally:
            stop = True
        versions = [w.result() for w in writers] + [1] * 4
    got = store.get_memories(n, ["user"], [str(r.id) for r in recs])
    assert min(versions[:4]) > 3 and [got[str(r.id)].record_version for r in recs] == versions
    assert [got[str(r.id)].content for r in recs[:4]] == [f"The heron stands, version {v}." for v in versions[:4]]


def test_repeated_purges_leave_nothing_and_the_store_stays_small(root, store):
    """WP-34: the filler is as large as the free space, however often text is deleted."""
    import time

    from humanai.purge import Purge
    s, layout = load(root)
    p = Purge(s, layout, store, None, lambda: None)
    text_store, q, mark = p.text_store(), store.driver.execute_query, f"SECRET{uuid.uuid4().hex}"
    for _ in range(4):
        q("UNWIND range(1, 400) AS i CREATE (:Junk {t: $t + i})", t=f"{mark} " * 150)
        q("MATCH (j:Junk) DELETE j")
        time.sleep(2)
        q("UNWIND range(1, 100) AS i CREATE (:Small {t: 'a short value that takes a whole block for itself ' + i})")
        time.sleep(4)  # a checkpoint
        size, complete = p.filler_bytes()
        assert complete
        store.scrub(size, 3)
        time.sleep(4)
        assert files_with(root / "data" / "neo4j", mark) == []
    assert text_store.stat().st_size < 16 * 2**20  # 2 MB was deleted each time
    q("MATCH (n:Small) DELETE n")


def test_word_search_never_fails_or_misses_while_its_index_is_rebuilt(store):
    n = ns()
    recs = [memory(n, content=f"The walrus number {i} sleeps.") for i in range(300)]
    for r in recs:
        store.create_memory(r)
    stop = False

    def search():
        counts = set()
        while not stop:
            counts.add(len(store.fulltext([[n, "user"]], ["walrus"], ["active"], 1000)))
        return counts
    with ThreadPoolExecutor(4) as ex:
        readers = [ex.submit(search) for _ in range(4)]
        try:
            for _ in range(4):
                store.scrub(2**20, 0)
        finally:
            stop = True
        assert [f.result() for f in readers] == [{300}] * 4


def test_entity_keys_written_with_the_name_are_hashed_once(root, store):
    from humanai.graph.migrations import _hash_entity_keys, entity_key
    n = ns()
    store.create_memory(memory(n, entity_refs=["kettle"]))
    q = "MATCH (e:Entity {namespace: $n}) RETURN e.key AS key, e.name AS name"
    store.driver.execute_query("MATCH (e:Entity {namespace: $n}) SET e.key = $k", n=n, k=f"{n}\x1fkettle")  # as before
    with store.driver.session(database=store.database) as s:
        _hash_entity_keys(s)
        _hash_entity_keys(s)
    store.create_memory(memory(n, entity_refs=["kettle"]))  # finds the same entity again
    assert [dict(r) for r in store.driver.execute_query(q, n=n).records] == [{"key": entity_key(n, "kettle"), "name": "kettle"}]


def test_expired_raw_text_asks_for_a_purge_too(store):
    n, ev = ns(), str(uuid.uuid4())
    store.record_event(n, "user", ev, NOW, "user", "chat", "raw words")
    before = store.last_text_removal()
    store.expire_event(n, ev, "raw trace age")
    assert store.last_text_removal() > (before or "")


def test_writes_fail_loudly_with_neo4j_stopped(root, store):
    """Last test: stops the isolated instance."""
    code, out = cli(root, "stop", timeout=180)
    assert code == 0, out
    rec = memory(ns())
    with pytest.raises(GraphUnavailable):
        store.create_memory(rec)
    with pytest.raises(GraphUnavailable):
        store.get_memory(rec.namespace, ["user"], rec.id)
    s, layout = load(root)
    with pytest.raises(GraphUnavailable):
        GraphStore.open(s, layout)
