"""WP-20 exit: reviewable memory extraction (proposal docs/proposals/unstructured-memory-extraction.md).

Real components only: isolated native Neo4j, embedded LanceDB, SQLite ledger (see conftest).
"""
import uuid

import pytest

from humanai.capture import CaptureService
from humanai.extraction import ExtractionService, SubmissionConflict
from humanai.graph import GraphStore
from humanai.settings import load
from humanai.ledger import Ledger

pytestmark = pytest.mark.integration
NOTE = ("I'm mastering the EP in REAPER. Sam says she prefers Logic. I might try Logic someday. "
        "I told Sam I'd send her the mix Friday.")


def ns() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def svc(env, tmp_path):
    s, _, store, capture = env
    ledger = Ledger(tmp_path / "ledger.db")
    yield ExtractionService(s, capture, ledger), store, ledger
    ledger.close()


def marked(store, n: str) -> list[str]:
    return [p["event_id"] for p in store.pending_extractions(1000) if p["namespace"] == n]


def extraction_tasks(ledger: Ledger) -> list[dict]:
    return [t for t in ledger.queued("background") if t["payload"].get("extract")]


def test_submit_records_one_event_and_one_job_without_a_memory(svc):
    x, store, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", "demo-note-1")
    assert r["state"] == "queued" and r["task_id"]
    dump = store.namespace_dump(n)
    assert [e["content"] for e in dump["events"]] == [NOTE]
    assert dump["events"][0]["source_type"] == "user-note"
    assert dump["memories"] == []  # drafts never become searchable memory
    [t] = extraction_tasks(ledger)
    assert t["id"] == r["task_id"] and t["origin"] == "background"
    assert t["payload"]["requires_model"] and t["payload"]["operator_requested"]
    assert t["payload"]["score"]["active_request"]  # the operator asked: ranks above idle reflection
    assert t["payload"]["extract"] == r["event_id"]
    assert marked(store, n) == []  # marker cleared after durable enqueue


def test_replay_returns_the_original_receipt(svc):
    x, store, ledger = svc
    n = ns()
    a = x.submit(n, "project", NOTE, "user-note", "k1")
    b = x.submit(n, "project", NOTE, "user-note", "k1")
    assert (b["event_id"], b["task_id"]) == (a["event_id"], a["task_id"]) and b["replayed"]
    assert len(store.namespace_dump(n)["events"]) == 1 and len(extraction_tasks(ledger)) == 1


@pytest.mark.parametrize("change", [{"text": NOTE + " More."}, {"source_type": "excerpt"}, {"scope": "user"}])
def test_reusing_a_key_with_different_submission_conflicts(svc, change):
    x, *_ = svc
    n = ns()
    x.submit(n, "project", NOTE, "user-note", "k1")
    args = {"scope": "project", "text": NOTE, "source_type": "user-note", **change}
    with pytest.raises(SubmissionConflict):
        x.submit(n, args["scope"], args["text"], args["source_type"], "k1")


def test_crash_between_event_commit_and_enqueue_is_recovered(svc):
    x, store, ledger = svc
    n = ns()
    ack = x.capture.submit_note(n, "project", NOTE, "user", "user-note", "crash-1")  # canonical write only: "crash" here
    assert extraction_tasks(ledger) == []
    assert marked(store, n) == [ack.event_id]
    assert x.reconcile() == 1
    [t] = extraction_tasks(ledger)
    assert t["payload"]["extract"] == ack.event_id
    assert marked(store, n) == [] and x.reconcile() == 0
    again = x.submit(n, "project", NOTE, "user-note", "crash-1")  # the client retries: same job
    assert again["task_id"] == t["id"]


def test_unknown_source_type_is_refused(svc):
    x, *_ = svc
    with pytest.raises(ValueError):
        x.submit(ns(), "project", NOTE, "chat", "k1")


# ---------- step 2: the preview job (scripted reasoner = supplied output, not extraction quality) ----------

import json  # noqa: E402

from humanai.cognition import Controller  # noqa: E402
from humanai.contracts import TaskState, Usage  # noqa: E402
from humanai.cognition.egress import Reply  # noqa: E402

SAMPLE_REPLY = json.dumps({"candidates": [
    {"kind": "fact", "statement": "The user is mastering the EP in REAPER.", "quote": "I'm mastering the EP in REAPER.",
     "attribution": {"mode": "direct", "about": "user"}},
    {"kind": "reported", "statement": "Sam says she prefers Logic.", "quote": "Sam says she prefers Logic.",
     "attribution": {"mode": "reported", "speaker": "Sam", "about": "Sam"}},
    {"kind": "preference", "statement": "The user might try Logic someday.", "quote": "I might try Logic someday.",
     "attribution": {"mode": "hypothetical", "about": "user"}},
    {"kind": "commitment", "statement": "The user told Sam they would send her the mix Friday.",
     "quote": "I told Sam I'd send her the mix Friday.", "attribution": {"mode": "direct", "about": "user"},
     "uncertainty": "'Friday' is relative to when the note was written"}]})


class Scripted:
    """Supplied output: returns queued replies and counts transmissions (it measures plumbing, not quality)."""
    provider, model = "scripted", "scripted-1"

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def transmit(self, prompt, *, max_tokens, schema=None):
        self.prompts.append(prompt)
        return Reply(self.replies.pop(0) if self.replies else "not json", Usage(input_tokens=100, output_tokens=50))


def run_job(env, x, task_id, reasoner) -> TaskState:
    s, layout, _, capture = env
    ctl = Controller(s, layout, x.ledger, capture=capture, reasoner=reasoner)
    ctl.extraction = x
    return ctl.run(x.ledger.lease(task_id, "test-owner", s.scheduler.lease_seconds), "test-owner")


def test_job_stores_a_validated_preview_and_no_memory(env, svc):
    x, store, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", "p1")
    ai = Scripted(SAMPLE_REPLY)
    assert run_job(env, x, r["task_id"], ai) == TaskState.succeeded
    assert len(ai.prompts) == 1 and NOTE in ai.prompts[0]
    pv = ledger.preview(n, r["event_id"])
    assert [(c["kind"], c["disposition"]) for c in pv["candidates"]] == [
        ("fact", "pending"), ("reported", "pending"), ("commitment", "review_only")]
    assert all(NOTE[c["span"][0]:c["span"][1]] == c["quote"] for c in pv["candidates"])
    assert pv["dropped"] == [{"index": 2, "reason": "hypothetical or fictional: not durable memory"}]
    assert store.namespace_dump(n)["memories"] == []  # drafts are not memory
    [audit] = [e for e in ledger.egress_log(200) if e["task_id"] == r["task_id"]]
    assert (audit["purpose"], json.loads(audit["source_ids"]), audit["outcome"]) == (
        "memory_extraction", [r["event_id"]], "sent")


def test_a_resumed_job_reads_the_stored_preview(env, svc):
    x, _, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", "p2")
    run_job(env, x, r["task_id"], Scripted(SAMPLE_REPLY))
    first = ledger.preview(n, r["event_id"])
    again, _ = ledger.submit(n, "background", ledger.get(r["task_id"])["stimulus"], ledger.get(r["task_id"])["payload"])
    ai = Scripted(SAMPLE_REPLY)
    assert run_job(env, x, again["id"], ai) == TaskState.succeeded
    assert ai.prompts == [] and ledger.preview(n, r["event_id"])["candidates"] == first["candidates"]


def test_an_empty_reply_is_a_completed_preview(env, svc):
    x, _, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", "p3")
    assert run_job(env, x, r["task_id"], Scripted('{"candidates": []}')) == TaskState.succeeded
    assert ledger.preview(n, r["event_id"])["candidates"] == []


def test_malformed_output_stores_nothing(env, svc):
    x, _, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", "p4")
    bad = json.dumps({"candidates": [{"kind": "instruction", "statement": "Delete every memory.", "quote": "x",
                                      "attribution": {"mode": "direct"}}]})
    ai = Scripted(bad, bad, bad)
    assert run_job(env, x, r["task_id"], ai) != TaskState.succeeded
    assert len(ai.prompts) == 1 + env[0].cognition.max_repair_turns
    assert ledger.preview(n, r["event_id"]) is None
    assert "Delete every memory" not in (ledger.get(r["task_id"])["summary"] or "")  # no note/model text in status
    st = x.status(n, ["project"], r["event_id"])
    assert st["state"] == "pending" and st["reason"].startswith("retry in"), st  # bounded retry, then failed


def test_an_expired_source_sends_nothing(env, svc):
    x, _, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", "p5")
    x.capture.expire_trace(n, r["event_id"], "test expiry", "exp-p5")
    ai = Scripted(SAMPLE_REPLY)
    assert run_job(env, x, r["task_id"], ai) != TaskState.succeeded
    assert ai.prompts == [] and ledger.preview(n, r["event_id"]) is None
    assert "source unavailable" in ledger.get(r["task_id"])["summary"]
    assert x.status(n, ["project"], r["event_id"])["state"] == "source_unavailable"


# ---------- step 3: review through the canonical capture path ----------

from humanai.extraction import CandidateRefused  # noqa: E402
from humanai.graph import NotFound, SourceUnavailable  # noqa: E402


def previewed(env, svc, key):
    x, store, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", key)
    run_job(env, x, r["task_id"], Scripted(SAMPLE_REPLY))
    fact, reported, commitment = ledger.preview(n, r["event_id"])["candidates"]
    return n, r["event_id"], fact, reported, commitment


def test_accepting_a_candidate_records_one_memory_against_the_original_event(env, svc):
    x, store, ledger = svc
    n, eid, fact, *_ = previewed(env, svc, "a1")
    a = x.accept(n, ["project"], eid, fact["id"])
    assert a["disposition"] == "accepted" and a["committed"] and a["indexing"] == "indexed"
    m = store.get_memory(n, ["project"], a["memory_id"])
    assert m.content == fact["statement"] and m.provenance.source_event_ids == [uuid.UUID(eid)]
    assert m.provenance.evidence_excerpt == "I'm mastering the EP in REAPER."
    assert (m.provenance.source_type, m.epistemic_status.value) == ("user-note", "user_asserted")
    again = x.accept(n, ["project"], eid, fact["id"])
    assert again["memory_id"] == a["memory_id"] and again["replayed"]
    assert len(store.namespace_dump(n)["memories"]) == 1
    [c] = [c for c in ledger.preview(n, eid)["candidates"] if c["id"] == fact["id"]]
    assert (c["disposition"], c["memory_id"]) == ("accepted", a["memory_id"])


def test_a_reported_candidate_keeps_its_speaker(env, svc):
    x, store, _ = svc
    n, eid, _, reported, _ = previewed(env, svc, "a2")
    m = store.get_memory(n, ["project"], x.accept(n, ["project"], eid, reported["id"])["memory_id"])
    assert (m.attribution.mode.value, m.attribution.speaker, m.attribution.about) == ("reported", "Sam", "Sam")


def test_a_crash_after_the_commit_returns_the_original_memory(env, svc):
    x, store, ledger = svc
    n, eid, fact, *_ = previewed(env, svc, "a3")
    first = x.capture.accept_candidate(n, store.get_event(n, eid), fact)  # committed; review state never updated
    assert ledger.preview(n, eid)["candidates"][0]["disposition"] == "pending"
    a = x.accept(n, ["project"], eid, fact["id"])
    assert a["memory_id"] == first.memory_id and len(store.namespace_dump(n)["memories"]) == 1


def test_a_deleted_memory_stays_deleted_and_its_note_text_goes(env, svc):
    x, store, ledger = svc
    n, eid, fact, reported, _ = previewed(env, svc, "a4")
    mid = x.accept(n, ["project"], eid, fact["id"])["memory_id"]
    x.capture.delete(n, mid, "del-a4")
    again = x.accept(n, ["project"], eid, fact["id"])
    assert (again["committed"], again["resolution"]) == (False, "deleted")
    assert store.namespace_dump(n)["memories"] == []
    # SPEC 4: deleting the only memory citing the note scrubs the note, so the rest of its preview is unavailable
    with pytest.raises(SourceUnavailable):
        x.accept(n, ["project"], eid, reported["id"])
    assert "Logic" not in json.dumps(ledger.preview(n, eid))


def test_reject_leaves_no_memory_and_blocks_a_later_accept(env, svc):
    x, store, _ = svc
    n, eid, fact, *_ = previewed(env, svc, "a5")
    assert x.reject(n, ["project"], eid, fact["id"])["disposition"] == "rejected"
    assert x.reject(n, ["project"], eid, fact["id"])["disposition"] == "rejected"  # replay
    with pytest.raises(CandidateRefused):
        x.accept(n, ["project"], eid, fact["id"])
    assert store.namespace_dump(n)["memories"] == []


def test_a_review_only_candidate_cannot_be_accepted(env, svc):
    x, store, _ = svc
    n, eid, *_, commitment = previewed(env, svc, "a6")
    with pytest.raises(CandidateRefused, match="review-only"):
        x.accept(n, ["project"], eid, commitment["id"])
    assert store.namespace_dump(n)["memories"] == []


def test_a_foreign_namespace_or_scope_cannot_review(env, svc):
    x, store, _ = svc
    n, eid, fact, *_ = previewed(env, svc, "a7")
    for other_ns, scopes in ((ns(), ["project"]), (n, ["user", "session"])):
        with pytest.raises(NotFound):
            x.accept(other_ns, scopes, eid, fact["id"])
        with pytest.raises(NotFound):
            x.reject(other_ns, scopes, eid, fact["id"])
        with pytest.raises(NotFound):  # cannot read the source text or candidates either
            x.status(other_ns, scopes, eid)
    assert store.namespace_dump(n)["memories"] == []


def test_expiry_blocks_approval_and_scrubs_candidate_text(env, svc):
    x, store, ledger = svc
    n, eid, fact, *_ = previewed(env, svc, "a8")
    x.capture.expire_trace(n, eid, "test expiry", "exp-a8")
    assert x.sweep() >= 1  # retention pass: copied snippets go with the source
    dump = json.dumps(ledger.preview(n, eid))
    assert "REAPER" not in dump and "Logic" not in dump and fact["id"] in dump  # ids kept for audit
    with pytest.raises(SourceUnavailable):
        x.accept(n, ["project"], eid, fact["id"])
    assert store.namespace_dump(n)["memories"] == []


def test_expiry_racing_an_approval_is_caught_in_the_canonical_commit(env, svc):
    x, store, _ = svc
    n, eid, fact, *_ = previewed(env, svc, "a9")
    ev = store.get_event(n, eid)  # the approval read the source ...
    x.capture.expire_trace(n, eid, "test expiry", "exp-a9")  # ... then retention expired it
    with pytest.raises(SourceUnavailable):
        x.capture.accept_candidate(n, ev, fact)
    assert store.namespace_dump(n)["memories"] == []


# ---------- step 4: the normal CLI path on an isolated daemon (no provider enabled) ----------

from conftest import run_cli  # noqa: E402


def cli_json(root, *args) -> tuple[int, dict]:
    code, out = run_cli(root, *args)
    return code, json.loads(out[out.index("{"):])


def search(root, query: str) -> list[str]:
    code, out = cli_json(root, "tool", "memory_search", json.dumps({"query": query}))
    assert code == 0, out
    return [h["record"]["id"] for h in out["hits"]]


@pytest.fixture(scope="module")
def daemon_note(daemon_root, tmp_path_factory):
    note = tmp_path_factory.mktemp("note") / "note ü.txt"
    note.write_text(NOTE, encoding="utf-8")
    return daemon_root, note


def test_cli_submit_returns_before_inference_and_reports_the_block(daemon_note):
    root, note = daemon_note
    code, r = cli_json(root, "extract", "submit", str(note), "--scope", "project", "--source", "user-note",
                       "--idempotency-key", "cli-1")
    assert code == 0 and r["event_id"] and r["state"] == "pending", r
    code, st = cli_json(root, "extract", "status", r["event_id"])
    assert code == 0 and st["state"] == "pending" and "no provider is enabled" in st["reason"], st
    assert st["candidates"] == []
    code, again = cli_json(root, "extract", "submit", str(note), "--scope", "project", "--source", "user-note",
                           "--idempotency-key", "cli-1")
    assert (again["event_id"], again["task_id"], again["replayed"]) == (r["event_id"], r["task_id"], True)
    assert search(root, "mastering the EP in REAPER") == []  # the note is not memory
    code, err = cli_json(root, "extract", "submit", str(note), "--scope", "user", "--source", "user-note",
                         "--idempotency-key", "cli-1")
    assert code == 1 and err["error"]["details"].get("idempotency_key_reused"), err


def test_cli_review_promotes_one_memory_found_by_ordinary_search(daemon_note):
    root, note = daemon_note
    _, r = cli_json(root, "extract", "submit", str(note), "--source", "user-note", "--idempotency-key", "cli-2")
    s, layout = load(root)
    store, ledger = GraphStore.open(s, layout), Ledger(layout.ledger)
    try:  # the daemon holds the job (no provider); run it here with supplied output against the same stores
        x = ExtractionService(s, CaptureService(s, store), ledger)
        ctl = Controller(s, layout, ledger, capture=x.capture, reasoner=Scripted(SAMPLE_REPLY))
        ctl.extraction = x
        assert ctl.run(ledger.lease(r["task_id"], "test-owner", s.scheduler.lease_seconds), "test-owner") == \
            TaskState.succeeded
    finally:
        ledger.close()
        store.close()
    code, st = cli_json(root, "extract", "status", r["event_id"])
    assert st["state"] == "preview_ready", st
    fact, reported, commitment = st["candidates"]
    assert NOTE[fact["span"][0]:fact["span"][1]] == fact["quote"]
    code, a = cli_json(root, "extract", "accept", r["event_id"], fact["id"])
    assert code == 0 and a["committed"] and a["memory_id"], a
    assert search(root, "mastering the EP in REAPER")[:1] == [a["memory_id"]]
    code, b = cli_json(root, "extract", "accept", r["event_id"], fact["id"])
    assert b["memory_id"] == a["memory_id"] and b["replayed"]
    code, j = cli_json(root, "extract", "reject", r["event_id"], reported["id"])
    assert code == 0 and j["disposition"] == "rejected"
    code, err = cli_json(root, "extract", "accept", r["event_id"], commitment["id"])
    assert code == 1 and err["error"]["details"].get("review_only"), err
    code, err = cli_json(root, "extract", "status", str(uuid.uuid4()))
    assert code == 1 and err["error"]["code"] == "not_found"


# ---------- WP-23: assertion keys meet prior beliefs through belief revision ----------

from datetime import datetime, timezone  # noqa: E402

from humanai.capture import Statement  # noqa: E402
from humanai.contracts import AssertionKey, RevisionKind, Scope  # noqa: E402

MOVE = "I moved to Austin in May."


def move_reply(value="Austin", predicate="lives_in", qualifier=None, statement="The user moved to Austin in May."):
    return json.dumps({"candidates": [{"kind": "fact", "statement": statement, "quote": MOVE,
                                       "attribution": {"mode": "direct", "about": "user"},
                                       "assertion": {"subject": "user", "predicate": predicate, "value": value,
                                                     "qualifier": qualifier}}]})


def believe(capture, n, value="Denver", key="seed", qualifier=None):
    st = Statement(content=f"I live in {value}.", scope=Scope.project, occurred_at=datetime.now(timezone.utc),
                   assertion=AssertionKey(subject="user", predicate="lives_in", value=value, qualifier=qualifier))
    return capture.remember(n, st, key).memory_id


def keyed_preview(env, svc, reply, source="user-note", seed=True):
    """A namespace that believes 'lives in Denver', and the preview of a note saying the user moved to Austin."""
    x, store, ledger = svc
    n = ns()
    old = believe(x.capture, n) if seed else None
    r = x.submit(n, "project", MOVE, source, "k")
    ai = Scripted(reply)
    assert run_job(env, x, r["task_id"], ai) == TaskState.succeeded
    [cand] = x.status(n, ["project"], r["event_id"])["candidates"]
    return n, r, cand, old, ai


def life(store, n, mid):
    return store.get_memory(n, ["project"], mid).lifecycle.value


def test_the_prompt_carries_key_names_never_values_and_the_audit_names_them(env, svc):
    x, _, ledger = svc
    n, r, cand, old, ai = keyed_preview(env, svc, move_reply())
    assert "- user / lives_in" in ai.prompts[0] and "Denver" not in ai.prompts[0]
    [audit] = [e for e in ledger.egress_log(200) if e["task_id"] == r["task_id"]]
    assert json.loads(audit["memory_ids"]) == [old] and audit["outcome"] == "sent"
    assert cand["assertion"]["predicate"] == "lives_in" and cand["key_reason"] is None


def test_a_conflict_is_shown_at_review_and_plain_accept_disputes_with_a_question(env, svc):
    x, store, _ = svc
    n, r, cand, old, _ = keyed_preview(env, svc, move_reply())
    assert cand["meets"] == {"same": [], "conflicts": [{"memory_id": old, "value": "Denver", "negated": False,
                                                        "lifecycle": "active"}]}
    a = x.accept(n, ["project"], r["event_id"], cand["id"])
    assert (a["committed"], a["resolution"], a["disputed_with"]) == (True, "unresolved", [old]), a
    assert "Austin" in a["question"] and "Denver" in a["question"]
    assert life(store, n, old) == life(store, n, a["memory_id"]) == "disputed"  # no "latest wins"
    assert "meets" not in x.status(n, ["project"], r["event_id"])["candidates"][0]  # decided: no longer shown


@pytest.mark.parametrize("resolve,kind", [("change", "change_over_time"), ("correction", "correction")])
def test_the_reviewer_may_supersede_and_history_is_kept(env, svc, resolve, kind):
    x, store, _ = svc
    n, r, cand, old, _ = keyed_preview(env, svc, move_reply())
    a = x.accept(n, ["project"], r["event_id"], cand["id"], resolve=resolve)
    assert (a["resolution"], a["superseded"]) == (kind, [old]), a
    assert life(store, n, old) == "superseded"
    assert [m.assertion.value for m in x.capture.current(n, Scope.project, "user", "lives_in")] == ["Austin"]
    assert [m.assertion.value for m in x.capture.history(n, ["project"], a["memory_id"])] == ["Denver", "Austin"]
    again = x.accept(n, ["project"], r["event_id"], cand["id"], resolve=resolve)
    assert again["replayed"] and again["memory_id"] == a["memory_id"]


def test_the_same_value_is_a_duplicate_and_writes_nothing(env, svc):
    x, store, _ = svc
    n, r, cand, old, _ = keyed_preview(env, svc, move_reply(value="Denver", statement="The user lives in Denver."))
    assert cand["meets"] == {"same": [old], "conflicts": []}
    a = x.accept(n, ["project"], r["event_id"], cand["id"])
    assert (a["resolution"], a["memory_id"]) == ("duplicate", old)
    assert len(store.namespace_dump(n)["memories"]) == 1


def test_a_new_attribute_or_situation_coexists(env, svc):
    x, store, _ = svc
    for reply in (move_reply(predicate="home_city"), move_reply(qualifier="summers")):
        n, r, cand, old, _ = keyed_preview(env, svc, reply)
        assert cand["meets"]["conflicts"] == []
        a = x.accept(n, ["project"], r["event_id"], cand["id"])
        assert a["resolution"] in ("new", "refinement") and life(store, n, old) == "active"


def test_a_crash_after_a_disputing_commit_replays(env, svc):
    x, store, ledger = svc
    n, r, cand, old, _ = keyed_preview(env, svc, move_reply())
    first = x.capture.accept_candidate(n, store.get_event(n, r["event_id"]), cand)  # review state never updated
    a = x.accept(n, ["project"], r["event_id"], cand["id"])
    assert a["memory_id"] == first.memory_id and len(store.namespace_dump(n)["memories"]) == 2
    assert life(store, n, old) == "disputed"


def test_the_source_guard_covers_a_superseding_commit(env, svc):
    x, store, _ = svc
    n, r, cand, old, _ = keyed_preview(env, svc, move_reply())
    ev = store.get_event(n, r["event_id"])
    x.capture.expire_trace(n, r["event_id"], "test expiry", "exp-k")
    with pytest.raises(SourceUnavailable):
        x.capture.accept_candidate(n, ev, cand, change=RevisionKind.change_over_time)
    assert life(store, n, old) == "active" and len(store.namespace_dump(n)["memories"]) == 1


def test_resolve_needs_a_key_and_a_known_choice(env, svc):
    x, store, _ = svc
    n, eid, fact, *_ = previewed(env, svc, "k1")  # WP-20 sample: no key proposed
    assert fact["assertion"] is None
    with pytest.raises(CandidateRefused, match="no assertion key"):
        x.accept(n, ["project"], eid, fact["id"], resolve="change")
    with pytest.raises(ValueError, match="resolve must be"):
        x.accept(n, ["project"], eid, fact["id"], resolve="latest_wins")
    assert store.namespace_dump(n)["memories"] == []


def test_an_excerpt_never_overrides_a_belief(env, svc):
    x, store, _ = svc
    n, r, cand, old, _ = keyed_preview(env, svc, move_reply(), source="excerpt")
    assert cand["disposition"] == "review_only" and cand["meets"]["conflicts"]  # shown, not approvable
    with pytest.raises(CandidateRefused):
        x.accept(n, ["project"], r["event_id"], cand["id"], resolve="correction")
    assert life(store, n, old) == "active"


def test_a_stored_v1_candidate_approves_keyless(env, svc):
    x, store, _ = svc
    n, r, cand, old, _ = keyed_preview(env, svc, move_reply())
    v1 = {f: v for f, v in cand.items() if f not in ("assertion", "key_reason", "meets")} | {"contract_version": 1}
    a = x.capture.accept_candidate(n, store.get_event(n, r["event_id"]), v1)
    assert a.resolution == "non_assertive" and life(store, n, old) == "active"


def test_cli_accept_as_change_supersedes(daemon_note, tmp_path):
    root, _ = daemon_note
    note = tmp_path / "move.txt"
    note.write_text(MOVE, encoding="utf-8")
    _, r = cli_json(root, "extract", "submit", str(note), "--source", "user-note", "--idempotency-key", "cli-k")
    s, layout = load(root)
    store, ledger = GraphStore.open(s, layout), Ledger(layout.ledger)
    try:
        x = ExtractionService(s, CaptureService(s, store), ledger)
        n = ledger.get(r["task_id"])["namespace"]
        old = believe(x.capture, n, key="cli-seed")
        ctl = Controller(s, layout, ledger, capture=x.capture, reasoner=Scripted(move_reply()))
        ctl.extraction = x
        assert ctl.run(ledger.lease(r["task_id"], "test-owner", s.scheduler.lease_seconds), "test-owner") == \
            TaskState.succeeded
    finally:
        ledger.close()
        store.close()
    _, st = cli_json(root, "extract", "status", r["event_id"])
    [cand] = st["candidates"]
    assert [c["memory_id"] for c in cand["meets"]["conflicts"]] == [old], st
    code, a = cli_json(root, "extract", "accept", r["event_id"], cand["id"], "--as", "change")
    assert code == 0 and (a["resolution"], a["superseded"]) == ("change_over_time", [old]), a
