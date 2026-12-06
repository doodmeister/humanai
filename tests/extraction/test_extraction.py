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
