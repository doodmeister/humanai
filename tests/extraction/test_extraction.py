"""WP-20 exit: reviewable memory extraction (proposal docs/proposals/unstructured-memory-extraction.md).

Real components only: isolated native Neo4j, embedded LanceDB, SQLite ledger (see conftest).
"""
import uuid

import pytest

from humanai.extraction import ExtractionService, SubmissionConflict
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


def test_an_expired_source_sends_nothing(env, svc):
    x, _, ledger = svc
    n = ns()
    r = x.submit(n, "project", NOTE, "user-note", "p5")
    x.capture.expire_trace(n, r["event_id"], "test expiry", "exp-p5")
    ai = Scripted(SAMPLE_REPLY)
    assert run_job(env, x, r["task_id"], ai) != TaskState.succeeded
    assert ai.prompts == [] and ledger.preview(n, r["event_id"]) is None
    assert "source unavailable" in ledger.get(r["task_id"])["summary"]
