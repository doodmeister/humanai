"""Reviewable memory extraction (WP-20, SPEC 5; docs/proposals/unstructured-memory-extraction.md).

A note the operator submits is stored as one source event plus a pending-extraction marker (one canonical write), then
one background job per event is enqueued in the ledger (dedup key = namespace + event) and the marker is cleared. A crash
between the two is recovered by `reconcile`, which re-enqueues marked events in bounded batches. Nothing here creates a
memory: candidates are only promoted by an individual review through the capture service.
"""
from __future__ import annotations

from humanai.capture import CaptureService, SubmissionConflict
from humanai.contracts import Scope, SourceActor, StimulusKind
from humanai.ledger import Ledger
from humanai.settings import Settings

# who wrote the text: an excerpt (pasted/imported) is not asserted by the operator; quoted speakers keep attribution
SOURCE_TYPES = {"excerpt": SourceActor.import_, "user-note": SourceActor.user}


class ExtractionService:
    def __init__(self, s: Settings, capture: CaptureService, ledger: Ledger):
        self.s, self.capture, self.ledger = s, capture, ledger

    def submit(self, namespace: str, scope: Scope | str, text: str, source_type: str, idempotency_key: str) -> dict:
        """Durable receipt before any inference. SubmissionConflict if the key names a different submission."""
        if source_type not in SOURCE_TYPES:
            raise ValueError(f"source type must be one of {sorted(SOURCE_TYPES)}, not {source_type!r}")
        if not text.strip():
            raise ValueError("the note is empty")
        ack = self.capture.submit_note(namespace, Scope(scope), text, SOURCE_TYPES[source_type], source_type,
                                       idempotency_key)
        t = self._enqueue(namespace, Scope(scope), ack.event_id)
        return {"event_id": ack.event_id, "task_id": t["id"], "state": t["state"], "replayed": ack.event_replayed}

    def reconcile(self) -> int:
        """Enqueue marked events (crash after the canonical write, before the ledger insert). Returns how many."""
        marked = self.capture.store.pending_extractions(self.s.extraction.reconcile_batch)
        for p in marked:
            self._enqueue(p["namespace"], Scope(p["scope"]), p["event_id"])
        return len(marked)

    def _enqueue(self, namespace: str, scope: Scope, event_id: str) -> dict:
        from humanai.cognition import stimulus
        # content-free stimulus: scheduler status and selection traces never carry the note's text
        stim = stimulus(StimulusKind.authorized_task, namespace, scope, f"extract memory candidates from note {event_id}",
                        [event_id])
        payload = {"requires_model": True, "operator_requested": True, "extract": event_id, "scopes": [scope.value],
                   "steps": [{"act": "record_memory", "extract": event_id, "reason": "operator submitted a note"}]}
        t, _ = self.ledger.submit(namespace, "background", stim, payload, dedup_key=f"extract:{namespace}:{event_id}",
                                  max_attempts=self.s.scheduler.max_attempts)
        self.capture.store.clear_extraction_marker(namespace, event_id)  # only after the durable enqueue (or discovery)
        return t


__all__ = ["ExtractionService", "SubmissionConflict", "SOURCE_TYPES"]
