"""SPEC 12 Milestone 1 exit, end to end on an isolated native install (S1, S2, S15 delete part):
doctor -> start -> store -> restart (CLI stop/start, fresh process objects) -> retrieve through real Neo4j +
LanceDB + MiniLM with its source event -> correct -> delete: gone from retrieval, vector rows and caches.
"""
import uuid
from datetime import datetime, timezone

import pytest

from conftest import Env, cli
from humanai.capture import Statement
from humanai.contracts import AssertionKey
from humanai.retrieval import Query, View

pytestmark = pytest.mark.integration


def test_m1_store_restart_retrieve_correct_delete(root):
    code, out = cli(root, "doctor")
    assert code == 0 and " 0 fail" in out, out
    n = f"m1-{uuid.uuid4().hex[:8]}"
    view = View(n, ("user",))
    e1 = Env(root)
    try:
        a = e1.cap.remember(n, Statement(content="I prefer metric units in every answer.", scope="user",
                                         occurred_at=datetime.now(timezone.utc),
                                         assertion=AssertionKey(subject="user", predicate="units", value="metric")),
                            "m1-store")
        assert a.committed and a.indexing == "indexed"
    finally:
        e1.close()

    for cmd in (("stop",), ("start", "--neo4j-only")):
        code, out = cli(root, *cmd)
        assert code == 0, out

    e2 = Env(root)  # fresh objects after the restart: nothing re-seeded
    try:
        q = Query("should distances be given in kilometres or miles?", view, event_id="m1-turn")
        pkt = e2.svc.context(q)
        assert str(pkt.items[0].memory_id) == a.memory_id
        assert e2.store.get_event(n, a.event_id)["content"] == "I prefer metric units in every answer."
        assert a.event_id in pkt.evidence_ids

        c = e2.cap.correct(n, ["user"], a.memory_id, "Correction: I want imperial units, not metric.", a.version,
                           "m1-correct", value="imperial")
        assert c.committed and c.resolution == "correction" and c.indexing == "indexed"
        pkt = e2.svc.context(q)  # same event id: the correction evicted the cached packet
        got = [str(i.memory_id) for i in pkt.items]
        assert got[0] == c.memory_id and a.memory_id not in got
        hist = e2.svc.search(Query("which units did I prefer before?", view))
        assert a.memory_id in [str(h.record.id) for h in hist.hits]

        for mid in (c.memory_id, a.memory_id):
            d = e2.cap.delete(n, mid, f"m1-del-{mid}")
            assert d.committed and d.indexing == "purged"
        for text in ("should distances be given in kilometres or miles?", "which units did I prefer before?"):
            for mode in ("dense", "lexical", "hybrid"):
                found = [str(h.record.id) for h in e2.svc.search(Query(text, view, mode=mode)).hits]
                assert a.memory_id not in found and c.memory_id not in found, (text, mode)
        assert e2.svc.context(q).items == []
        assert e2.idx.indexed_versions([a.memory_id, c.memory_id]) == {}
        assert e2.idx._t().count_rows(f"namespace = '{n}'") == 0
        assert e2.store.is_tombstoned(a.memory_id) and e2.store.is_tombstoned(c.memory_id)
    finally:
        e2.close()
