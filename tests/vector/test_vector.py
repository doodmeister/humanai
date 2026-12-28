"""WP-04 exit: embeddings, vector index, projector, stale rejection, degraded health, reindex (SPEC 4, 10).

Real components: pinned MiniLM via ONNX Runtime, embedded LanceDB, isolated native Neo4j (see conftest).
"""
import os
import random
import shutil
import subprocess
import sys
import textwrap
import uuid

import numpy as np
import pytest

from conftest import cli, memory
from humanai.embedding import EmbeddingUnavailable, chunks, shared
from humanai.graph import GraphUnavailable
from humanai.projector import build_rows, project_once
from humanai.vector import (ReindexFailed, VectorIndex, current_generation, reindex, reject_stale, validate)

pytestmark = pytest.mark.integration


def ns() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


def idx(env) -> VectorIndex:
    s, layout, _, emb = env
    return VectorIndex.open_current(s, layout, emb.version, emb.dim)  # fresh handle sees other writers


def drain(env):
    s, _, store, emb = env
    while store.outbox_pending_count():
        st = project_once(s, store, idx(env), emb)
        assert not st.failed, st.failed


def bump(rec, content):
    return rec.model_copy(update={"content": content,
                                  "indexing": rec.indexing.model_copy(update={"content_version": rec.indexing.content_version + 1})})


def test_embedding_provider_is_shared_normalized_and_pinned(env):
    s, layout, _, emb = env
    assert shared(s, layout) is emb and emb.version.endswith("@1110a243fdf4706b3f48f1d95db1a4f5529b4d41")
    v = emb.embed(["The user prefers tabs.", "Neo4j listens on loopback."])
    assert v.shape == (2, 384) and v.dtype == np.float32 and np.allclose((v ** 2).sum(1), 1, atol=1e-5)
    assert emb.embed([]).shape == (0, 384)
    parts, cut = chunks("x" * 5000, 1000, 100, 3)
    assert len(parts) == 3 and cut and all(len(p) <= 1000 for p in parts)


def test_missing_model_is_unavailable_not_silent(env, tmp_path):
    s, _, _, _ = env
    from humanai.embedding import EmbeddingProvider
    from humanai.settings import Layout
    with pytest.raises(EmbeddingUnavailable, match="provision"):
        EmbeddingProvider(s, Layout(tmp_path))


def test_out_of_order_and_duplicate_delivery_converge(env):
    s, _, store, emb = env
    drain(env)
    n = ns()
    rec = memory(n, "The user prefers tabs for indentation.")
    store.create_memory(rec)
    v2 = bump(rec, "The user prefers spaces for indentation.")
    store.update_memory(v2, expected_version=1)
    v3 = bump(v2, "The user prefers two-space indentation in YAML files.")
    store.update_memory(v3, expected_version=2)
    st = project_once(s, store, idx(env), emb)  # three events for one record -> one write at v3
    assert st.written >= 1 and not st.failed
    i = idx(env)
    assert i.indexed_versions([str(rec.id)]) == {str(rec.id): 3}
    hit = i.search(emb.embed(["YAML indentation"], query=True)[0], n, ["user"], 3)
    assert hit.mode == "exact" and hit.candidates[0].record_id == str(rec.id) and hit.candidates[0].record_version == 3

    # an older version arriving late never replaces the newer indexed one
    old = store.get_memory(n, ["user"], rec.id).model_copy(update={"record_version": 2})
    assert i.upsert(str(rec.id), 2, build_rows(s, old, emb)) == "stale"
    assert i.indexed_versions([str(rec.id)]) == {str(rec.id): 3}

    # duplicate delivery: re-open the acked events, project again -> no change, events acked again
    store.driver.execute_query("MATCH (o:Outbox {record_id: $id}) SET o.acked = false", {"id": str(rec.id)},
                               database_=store.database)
    st = project_once(s, store, idx(env), emb)
    assert st.written == 0 and st.unchanged >= 1 and st.acked >= 3
    assert idx(env)._t().count_rows(f"record_id = '{rec.id}'") == 1


def test_crash_after_vector_write_before_ack(env, root):
    s, _, store, emb = env
    drain(env)
    n = ns()
    rec = memory(n, "Backups are stored on the external drive labeled ARCHIVE. " * 40)  # several chunks
    store.create_memory(rec)
    code = textwrap.dedent(f"""
        import os
        from pathlib import Path
        from humanai.embedding import shared
        from humanai.graph import GraphStore
        from humanai.projector import project_once
        from humanai.settings import load
        from humanai.vector import VectorIndex
        s, layout = load(Path({str(root)!r}))
        emb = shared(s, layout)
        store = GraphStore.open(s, layout)
        project_once(s, store, VectorIndex.open_current(s, layout, emb.version, emb.dim), emb,
                     after_vector_write=lambda: os._exit(9))
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=300, encoding="utf-8")
    assert r.returncode == 9, r.stderr
    nrows = len(chunks(rec.content, s.embedding.chunk_chars, s.embedding.chunk_overlap_chars, s.embedding.max_chunks)[0])
    assert idx(env)._t().count_rows(f"record_id = '{rec.id}'") == nrows  # vector write happened
    assert [e for e in store.pending_outbox(10_000) if e.record_id == str(rec.id)]  # ack did not
    st = project_once(s, store, idx(env), emb)
    assert not st.failed and st.acked >= 1
    assert not [e for e in store.pending_outbox(10_000) if e.record_id == str(rec.id)]
    assert idx(env)._t().count_rows(f"record_id = '{rec.id}'") == nrows  # no duplicates
    assert idx(env).indexed_versions([str(rec.id)]) == {str(rec.id): 1}


def test_stale_candidates_rejected_against_canonical(env):
    s, _, store, emb = env
    drain(env)
    n = ns()
    a = memory(n, "The team standup is at 9:30 every weekday.")
    b = memory(n, "The standup moved to the big meeting room.")
    c = memory(n, "Standup notes are posted in the project channel.", scope="project")
    for r in (a, b, c):
        store.create_memory(r)
    drain(env)
    store.update_memory(bump(a, "The team standup is at 10:00 every weekday."), expected_version=1)
    store.delete_memory(n, b.id)
    q = emb.embed(["when is the daily standup?"], query=True)[0]
    cands = idx(env).search(q, n, ["user", "project"], 10).candidates  # projector has NOT run
    assert {x.record_id for x in cands} == {str(a.id), str(b.id), str(c.id)}
    v = reject_stale(store, n, ["user"], cands)
    reasons = {cand.record_id: why for cand, why in v.rejected}
    assert v.accepted == []
    assert "stale" in reasons[str(a.id)] and "absent" in reasons[str(b.id)] and "absent" in reasons[str(c.id)]
    drain(env)
    cands = idx(env).search(q, n, ["user"], 10).candidates
    v = reject_stale(store, n, ["user"], cands)
    assert [(cand.record_id, rec.record_version) for cand, rec in v.accepted] == [(str(a.id), 2)]
    assert reject_stale(store, n, ["user"], cands, lifecycles=["archived"]).accepted == []


def _small_index(env, path) -> VectorIndex:
    s, _, _, emb = env
    i = VectorIndex(s, path, emb.version, emb.dim)
    recs = [memory("n", f"fact number {k} about the workstation") for k in range(20)]
    i.upsert_many([(str(r.id), 1, build_rows(s, r, emb)) for r in recs])
    assert i.health().healthy
    return i


@pytest.mark.skipif(sys.platform != "win32", reason="exclusive share-mode lock is a Windows behavior")
def test_locked_store_reports_degraded(env, tmp_path):
    import win32file
    s, _, _, emb = env
    path = tmp_path / "locked"
    _small_index(env, path)
    handles = [win32file.CreateFile(str(f), win32file.GENERIC_READ, 0, None, win32file.OPEN_EXISTING, 0, None)
               for f in path.rglob("*") if f.is_file()]
    try:
        h = VectorIndex(s, path, emb.version, emb.dim).health()
        assert not h.healthy and h.status == "degraded", h
    finally:
        for hd in handles:
            hd.Close()
    assert VectorIndex(s, path, emb.version, emb.dim).health().healthy


def test_corrupt_store_reports_degraded(env, tmp_path):
    s, _, _, emb = env
    path = tmp_path / "corrupt"
    _small_index(env, path)
    files = [f for f in path.rglob("*.lance") if f.is_file()]
    assert files
    for f in files:
        f.write_bytes(os.urandom(f.stat().st_size))
    h = VectorIndex(s, path, emb.version, emb.dim).health()
    assert not h.healthy and h.status == "degraded", h


def test_ann_mode_recall_and_rows_before_refresh(env, tmp_path):
    s, _, _, emb = env
    rng = random.Random(7)
    subj = ["the user", "the build", "the backup job", "the test suite", "the daemon", "the graph store",
            "the release", "the laptop", "the projector", "the scheduler"]
    verb = ["fails", "runs", "stops", "slows down", "needs review", "was moved", "is configured", "restarts"]
    when = ["on Mondays", "after midnight", "during the standup", "when the disk is full", "in March",
            "on battery power", "after an upgrade", "under load", "at login", "during backups"]
    texts = [f"{rng.choice(subj)} {rng.choice(verb)} {rng.choice(when)} (note {k})" for k in range(2400)]
    recs = [memory("ann", t) for t in texts]
    vecs = emb.embed(texts)
    i = VectorIndex(s, tmp_path / "ann", emb.version, emb.dim)
    from humanai.vector import rows_for
    i.upsert_many([(str(r.id), 1, rows_for(r, v[None, :], [r.content], emb.version)) for r, v in zip(recs, vecs)])
    assert i.search(vecs[0], "ann", ["user"], 5).mode == "exact"
    assert "ann index built" in i.maintain()
    queries = emb.embed([f"{rng.choice(subj)} {rng.choice(verb)} {rng.choice(when)}" for _ in range(50)], query=True)
    overlap = []
    for q in queries:
        a = i.search(q, "ann", ["user"], 10)
        e = i.search(q, "ann", ["user"], 10, exact=True)
        assert a.mode == "ann" and e.mode == "exact" and e.probed_fraction == 1.0
        assert a.probed_fraction < 0.5  # a real partial probe, not a full scan labeled ANN
        some = [str(r.id) for r in recs[::60]]  # a time window's ids (WP-35): all compared, none missed
        w = i.search(q, "ann", ["user"], 40, ids=some)
        assert w.mode == "exact" and {c.record_id for c in w.candidates} == set(some)
        overlap.append(len({c.record_id for c in a.candidates} & {c.record_id for c in e.candidates}) / 10)
    recall = sum(overlap) / len(overlap)
    print(f"ANN recall@10 vs exact over 50 queries, 2400 rows, {i.ann_partitions()} partitions, "
          f"probed {a.probed_fraction:.2f}: {recall:.3f}")
    assert recall >= 0.9

    new = [memory("ann", f"brand new unindexed fact {k} about quarterly invoices") for k in range(30)]
    nv = emb.embed([r.content for r in new])
    i.upsert_many([(str(r.id), 1, rows_for(r, v[None, :], [r.content], emb.version)) for r, v in zip(new, nv)])
    res = i.search(nv[3], "ann", ["user"], 1)
    assert res.mode == "ann" and res.unindexed_rows == 30 and res.candidates[0].record_id == str(new[3].id)
    assert "optimized" in i.maintain()
    assert i.search(nv[3], "ann", ["user"], 1).unindexed_rows == 0


def test_a_record_without_content_is_indexed_by_its_summary(env):
    """WP-35 (decisions.md #81)."""
    s, _, _, emb = env
    rows = build_rows(s, memory("sum", " ", summary="the boiler was serviced in May"), emb)
    [want] = emb.embed(["the boiler was serviced in May"])
    assert len(rows) == 1 and np.allclose(rows[0]["vector"], want, atol=1e-5)


def test_exact_regime_compacts_one_fragment_per_write(env, tmp_path):
    """Incident (WP-19 perf, decisions.md): each capture appends a LanceDB fragment; below ann_min_rows maintain()
    never compacted, so exact search paid per-fragment overhead (599 fragments at 604 rows: 32 ms vs 5 ms)."""
    s, _, _, emb = env
    i = VectorIndex(s, tmp_path / "frag", emb.version, emb.dim)
    texts = [f"fragment fact {k}: the invoice job runs at {k % 24}:00" for k in range(s.vector.compact_min_fragments + 8)]
    recs = [memory("frag", t) for t in texts]
    vecs = emb.embed(texts)
    from humanai.vector import rows_for
    for r, v in zip(recs, vecs):  # one write per record, like foreground captures
        i.upsert_many([(str(r.id), 1, rows_for(r, v[None, :], [r.content], emb.version))])
    assert i.fragments() > s.vector.compact_min_fragments
    assert i.health().extra["fragments"] == i.fragments()  # doctor's warning reads this (incident #39)
    msg = i.maintain()
    assert msg.startswith("exact:") and "compacted" in msg, msg
    assert i.fragments() == 1
    hit = i.search(vecs[5], "frag", ["user"], 1)
    assert hit.mode == "exact" and hit.candidates[0].record_id == str(recs[5].id)
    assert "compacted" not in i.maintain()  # nothing to do the second time


def test_projector_skips_records_already_indexed_at_their_version(env):
    """Incident (WP-19 perf, decisions.md #39): a foreground capture indexes its record at once, and its outbox event
    then made the projector embed the same record again before the version guard dropped the result (idle CPU)."""
    s, _, store, emb = env
    drain(env)
    n = ns()
    done = [memory(n, f"already indexed fact {k}: the archive job runs nightly") for k in range(5)]
    fresh = memory(n, "a fact that only the projector will index")
    for r in [*done, fresh]:
        store.create_memory(r)
    i = idx(env)
    i.upsert_many([(str(r.id), r.record_version, build_rows(s, r, emb)) for r in done])
    calls = []

    class Spy:
        version, dim = emb.version, emb.dim

        def embed(self, texts, query=False):
            calls.append(list(texts))
            return emb.embed(texts, query)

    st = project_once(s, store, i, Spy())
    assert not st.failed and st.unchanged == 5 and st.written == 1, st
    assert calls == [[fresh.content]], calls
    assert store.outbox_pending_count() == 0


def test_reindex_validates_then_switches(env, root):
    s, layout, store, emb = env
    drain(env)
    n = ns()
    recs = [memory(n, f"reindex fact {k}: the cache lives under the data folder") for k in range(12)]
    for r in recs:
        store.create_memory(r)
    drain(env)
    old = current_generation(layout)
    gen = reindex(s, layout, store, emb, say=lambda *_: None)
    assert gen != old and current_generation(layout) == gen and (layout.vector / old).exists()
    new = idx(env)
    assert new.generation == gen and new.health().healthy
    assert new.indexed_versions([str(r.id) for r in recs]) == {str(r.id): 1 for r in recs}
    assert new._t().count_rows() >= store.memory_count()

    # validation catches a generation that is missing a canonical record
    broken = VectorIndex(s, layout.vector / "gen-broken", emb.version, emb.dim)
    broken.upsert_many([(str(r.id), 1, build_rows(s, r, emb)) for r in recs[1:]])
    probs = validate(broken, {str(r.id): (1, n) for r in recs}, emb, recs[:2])
    assert any("missing" in p for p in probs) and any("self-retrieval" in p for p in probs)
    shutil.rmtree(layout.vector / "gen-broken")


def test_validation_accepts_twins_but_not_a_wrong_vector(env):
    """Incident (decisions.md #77): two memories with the same text made every reindex fail."""
    s, layout, _, emb = env
    n = ns()
    twins = [memory(n, "The gateway port is 9000") for _ in range(2)]
    odd = memory(n, "Backups run at midnight")
    wrong = odd.model_copy(update={"content": "Cats sleep all day"})  # the row under this id holds other text
    i = VectorIndex(s, layout.vector / "gen-twins", emb.version, emb.dim)
    try:
        i.upsert_many([(str(r.id), 1, build_rows(s, r, emb)) for r in (*twins, wrong)])
        expected = {str(r.id): (1, n) for r in (*twins, odd)}
        assert validate(i, expected, emb, twins) == []
        i.upsert_many([(str(x.id), 1, build_rows(s, x, emb)) for x in [memory(n, odd.content)]])
        assert f"self-retrieval failed for {odd.id}" in validate(i, expected, emb, [*twins, odd])
    finally:
        shutil.rmtree(layout.vector / "gen-twins", ignore_errors=True)


def test_reindex_failure_keeps_serving_old_generation_and_store_down(env, root):
    """Last: stops the isolated Neo4j. A failed build leaves CURRENT and the old generation untouched."""
    s, layout, store, emb = env
    before = current_generation(layout)
    code, out = cli(root, "stop", timeout=180)
    assert code == 0, out
    with pytest.raises(ReindexFailed, match="still serving"):
        reindex(s, layout, store, emb, say=lambda *_: None)
    assert current_generation(layout) == before
    assert sorted(p.name for p in layout.vector.glob("gen-*"))[-1] == before
    assert idx(env).health().healthy  # vector side still serves
    with pytest.raises(GraphUnavailable):
        project_once(s, store, idx(env), emb)


# ---------- WP-33: the text of a deleted record leaves the files, not only the results ----------

def files_with(folder, text: str) -> list[str]:
    return [str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file() and text.encode() in p.read_bytes()]


@pytest.mark.parametrize("rows", [12, 2100])  # exact search, and an ANN index (ann_min_rows = 2000 here)
def test_purge_removes_deleted_text_from_every_file(env, tmp_path, rows):
    from humanai.vector import rows_for
    s, _, _, emb = env
    ix = VectorIndex(s, tmp_path / "gen-0001", emb.version, emb.dim)
    recs = [memory("purge", f"note {i} " + ("ZEBRAMARK" if i == 5 else "KEEPMARK" if i == 6 else "")) for i in range(rows)]
    vecs = np.random.default_rng(1).normal(size=(rows, emb.dim)).astype(np.float32)
    ix.upsert_many([(str(r.id), 1, rows_for(r, vecs[i:i + 1], [r.content], emb.version)) for i, r in enumerate(recs)])
    ix.maintain()
    ix.delete(str(recs[5].id))
    assert files_with(tmp_path, "ZEBRAMARK"), "a delete alone already removes the text: this test proves nothing"
    ix.purge()
    assert files_with(tmp_path, "ZEBRAMARK") == []
    assert files_with(tmp_path, "KEEPMARK") and ix.table.count_rows() == rows - 1
    again = VectorIndex(s, tmp_path / "gen-0001", emb.version, emb.dim)  # what a restart opens
    assert again.health().healthy and again.indexed_versions([str(recs[6].id)]) == {str(recs[6].id): 1}
    assert again.health().mode == ("ann" if rows > 2000 else "exact")


def test_searches_keep_working_while_the_files_are_purged(env, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from humanai.vector import rows_for
    s, _, _, emb = env
    ix = VectorIndex(s, tmp_path / "gen-0001", emb.version, emb.dim)
    recs = [memory("purge", f"note {i}") for i in range(300)]
    vecs = np.random.default_rng(1).normal(size=(300, emb.dim)).astype(np.float32)
    ix.upsert_many([(str(r.id), 1, rows_for(r, vecs[i:i + 1], [r.content], emb.version)) for i, r in enumerate(recs)])
    stop = False

    def search():
        n = 0
        while not stop:
            assert ix.table.search(vecs[0].tolist(), vector_column_name="vector").limit(3).to_list()
            n += 1
        return n
    with ThreadPoolExecutor(4) as ex:
        readers = [ex.submit(search) for _ in range(4)]
        try:
            for r in recs[1:6]:
                ix.delete(str(r.id))
                ix.purge()
        finally:
            stop = True
        assert all(f.result() > 0 for f in readers)


def test_purge_drops_the_generations_that_are_not_served(env, tmp_path):
    from humanai.settings import Layout
    from humanai.vector import base_dir, drop_old_generations, switch_generation
    layout = Layout(tmp_path)
    for g in ("gen-0001", "gen-0002"):
        (base_dir(layout) / g).mkdir(parents=True)
        (base_dir(layout) / g / "x").write_text(g, encoding="utf-8")
    switch_generation(layout, "gen-0002")
    assert drop_old_generations(layout) == ["gen-0001"]
    assert [p.name for p in base_dir(layout).glob("gen-*")] == ["gen-0002"]
    assert drop_old_generations(layout) == []


def test_question_rows_are_searched_apart_from_the_text(env):
    """WP-36: a saved question is its own row, so it never changes how the text itself ranks."""
    s, _, _, emb = env
    n, i = f"q-{uuid.uuid4().hex[:8]}", idx(env)
    asked = memory(n, "Vega keeps its general ledger in NetSuite.", questions=["What ERP do we use?", "Where are the books?"])
    plain = memory(n, "Vega payroll runs on the 15th.")
    i.upsert_many([(str(r.id), 1, build_rows(s, r, emb)) for r in (asked, plain)])
    q = emb.embed(["What ERP do we use?"], query=True)[0]
    by_text = i.search(q, n, ["user"], 5).candidates
    assert {c.record_id for c in by_text} == {str(asked.id), str(plain.id)} and max(c.score for c in by_text) < 0.9
    by_question = i.search(q, n, ["user"], 5, questions=True).candidates
    assert [c.record_id for c in by_question] == [str(asked.id)] and by_question[0].score > 0.99
    fewer = asked.model_copy(update={"questions": [], "record_version": 2})
    i.upsert(str(asked.id), 2, build_rows(s, fewer, emb))
    assert i.search(q, n, ["user"], 5, questions=True).candidates == []
    assert len(i.search(q, n, ["user"], 5).candidates) == 2
