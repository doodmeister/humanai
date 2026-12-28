"""Capture and belief revision (SPEC 5): THE single door for canonical memory writes (SPEC 3.2).

Pipeline: durable scoped source event (idempotent) -> validated record with attribution and
normalized epistemic status -> conflict resolution against the same assertion key -> one atomic
canonical commit (+ outbox) -> optional immediate indexing so explicit captures report `indexed`.
Unstructured text needs a reasoner to extract memories; without one the event is acknowledged with
`extraction_pending` and nothing is guessed (no keyword-extraction substitute).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pydantic import Field

from humanai.contracts import (AssertionKey, Attribution, AttributionMode, CommitmentClose, Contract, EntityAlias,
                               EpistemicStatus, IndexingStatus, Lifecycle, MAX_QUESTIONS, MemoryKind, MemoryRecord,
                               MergeConflict, MergePreview, Question, RevisionKind, Scope, SourceActor, UtcDatetime, norm_name)
from humanai.graph import GraphStore, Resurrection, VersionConflict
from humanai.settings import Settings

_ID_NS = uuid.UUID("6f1c4b0e-2a57-4d3e-9b8a-0c5e7d1f3a21")  # memory ids derive from their source event
AUTHORITY = {EpistemicStatus.tool_verified: 4, EpistemicStatus.user_asserted: 3, EpistemicStatus.observed: 3,
             EpistemicStatus.inferred: 1, EpistemicStatus.generated_summary: 1, EpistemicStatus.hypothetical: 0}
log = logging.getLogger(__name__)
OPEN = (Lifecycle.active, Lifecycle.disputed, Lifecycle.candidate)


class Statement(Contract):
    """An explicit capture request (remember / experience_record), already validated at the boundary."""
    content: str = Field(min_length=1)
    scope: Scope
    occurred_at: UtcDatetime
    kind: MemoryKind = MemoryKind.semantic
    source_actor: SourceActor = SourceActor.user
    source_type: str = "chat"
    attribution: Attribution = Attribution(mode=AttributionMode.direct)
    assertion: AssertionKey | None = None
    change: RevisionKind | None = None  # explicit signal: "actually ..." = correction, "now ..." = change over time
    requested_status: EpistemicStatus | None = None  # may only LOWER the derived status
    verified_receipt: str | None = None  # tool_verified requires a receipt id
    confidence: float | None = Field(default=None, ge=0, le=1)
    importance: float = Field(default=0.5, ge=0, le=1)
    entities: list[str] = []
    tags: list[str] = []
    questions: list[Question] = Field(default=[], max_length=MAX_QUESTIONS)
    evidence: str | None = None
    valid_from: UtcDatetime | None = None
    sources: list[str] = []  # memory ids this record is derived from (WP-15): a corrected/deleted source makes it stale


class InvalidMerge(ValueError):
    """A merge or unmerge the WP-24 rules refuse (self-merge, chain, the author as an alias)."""


class SubmissionConflict(Exception):
    """An idempotency key was reused for a different submission (text, source type or scope)."""


@dataclass
class Ack:
    """What actually happened. `committed` is True only after a canonical commit (or its replay)."""
    committed: bool
    resolution: str  # new | duplicate | correction | change_over_time | refinement | different_subject |
    #                  unresolved | low_authority_disputed | non_assertive | replayed | deleted | event_only
    memory_id: str | None = None
    version: int | None = None
    event_id: str | None = None
    indexing: IndexingStatus = IndexingStatus.pending
    superseded: list[str] = field(default_factory=list)
    disputed_with: list[str] = field(default_factory=list)
    question: str | None = None
    cleared_value: str | None = None  # a correction dropped this structured value, and no new one was given
    extraction_pending: bool = False
    detail: str = ""
    event_replayed: bool = False  # the idempotency key was seen before (the original event was returned)


def epistemic_for(st: Statement) -> EpistemicStatus:
    """Derive the strongest status the source can support; a request may only lower it (SPEC 5)."""
    if st.attribution.mode in (AttributionMode.hypothetical, AttributionMode.fictional):
        return EpistemicStatus.hypothetical
    derived = {SourceActor.user: EpistemicStatus.user_asserted, SourceActor.import_: EpistemicStatus.user_asserted,
               SourceActor.tool: EpistemicStatus.tool_verified if st.verified_receipt else EpistemicStatus.observed,
               SourceActor.provider: EpistemicStatus.inferred, SourceActor.assistant: EpistemicStatus.inferred,
               SourceActor.system: EpistemicStatus.inferred}[st.source_actor]
    if st.requested_status is not None and AUTHORITY[st.requested_status] < AUTHORITY[derived]:
        return st.requested_status
    return derived


def is_fact_about_user(r: MemoryRecord) -> bool:
    """The false-memory predicate: what normal recall may present as a lived/known fact about the user."""
    return (r.attribution.mode == AttributionMode.direct and r.attribution.about == "user"
            and r.epistemic_status in (EpistemicStatus.observed, EpistemicStatus.user_asserted,
                                       EpistemicStatus.tool_verified)
            and r.lifecycle == Lifecycle.active)


def _same_value(a: AssertionKey, b: AssertionKey) -> bool:
    return a.value.strip().casefold() == b.value.strip().casefold() and a.negated == b.negated


class CaptureService:
    def __init__(self, s: Settings, store: GraphStore, index=None, embedder=None, reasoner=None):
        self.s, self.store, self.index, self.embedder, self.reasoner = s, store, index, embedder, reasoner
        self.invalidators: list[Callable[[str, str], None]] = []  # caches register (namespace, memory_id) hooks
        self.deletion_ledger: Path | None = None  # content-free deletion ledger (the daemon sets data/deletions.jsonl)
        # ponytail: one lock per (namespace, scope) for assertion writes, merges and unmerges, in this process: the
        # daemon is the only writer process (WP-07), and a merge group spans keys (WP-24). Per-group locks if
        # assertion-write throughput ever matters.
        self._locks: dict[tuple, threading.Lock] = defaultdict(threading.Lock)
        self._locks_guard = threading.Lock()

    # ---------- step 1: durable source event ----------

    def capture_event(self, namespace: str, scope: Scope, content: str, source_actor: SourceActor, source_type: str,
                     occurred_at: datetime, idempotency_key: str) -> Ack:
        w = self.store.record_event(namespace, scope, uuid.uuid4(), occurred_at, SourceActor(source_actor).value,
                                    source_type, content, idempotency_key=f"event:{idempotency_key}")
        return Ack(True, "event_only", event_id=w.record_id, extraction_pending=self.reasoner is None,
                   detail="no reasoner configured: extraction pending" if self.reasoner is None else "",
                   event_replayed=w.replayed)

    def submit_note(self, namespace: str, scope: Scope, content: str, source_actor: SourceActor, source_type: str,
                    idempotency_key: str, occurred_at: datetime | None = None) -> Ack:
        """WP-20: a note submitted for reviewable extraction. The event and its pending-extraction marker commit in
        one canonical write; no memory is created here. A replayed key must name the same submission."""
        w = self.store.record_event(namespace, scope, uuid.uuid4(), occurred_at or datetime.now(timezone.utc),
                                    SourceActor(source_actor).value, source_type, content,
                                    idempotency_key=f"note:{idempotency_key}", extraction=True)
        if w.replayed:
            self._same_submission(namespace, w.record_id, scope, content, idempotency_key, source_type)
        return Ack(True, "event_only", event_id=w.record_id, extraction_pending=True, event_replayed=w.replayed)

    def _same_submission(self, namespace: str, event_id: str, scope: Scope, content: str, idempotency_key: str,
                         source_type: str | None = None) -> None:
        """A replayed key must name the submission it was first used for: SubmissionConflict otherwise."""
        ev = self.store.get_event(namespace, event_id) or {}
        sha = (hashlib.sha256(ev["content"].encode()).hexdigest() if ev.get("content") is not None
               else ev.get("content_sha256"))  # expired text keeps its hash; deletion-scrubbed text cannot be compared
        if (ev.get("scope") != Scope(scope).value or (source_type is not None and ev.get("source_type") != source_type)
                or (sha is not None and sha != hashlib.sha256(content.encode()).hexdigest())):
            raise SubmissionConflict(f"idempotency key {idempotency_key!r} was used for a different submission "
                                     f"(event {event_id}); nothing was written: use a new key for new text")

    def accept_candidate(self, namespace: str, event: dict, cand: dict, change: RevisionKind | None = None) -> Ack:
        """WP-20: a reviewed extraction candidate becomes memory against its ORIGINAL event (no new input event).
        The memory id derives from (event, candidate n) and the write key from (event, candidate id), so a retry after
        the commit replays the original receipt and a deleted memory stays deleted. The commit is refused
        (graph.SourceUnavailable) unless the event still holds the text the candidate was read from.
        WP-23: a candidate with a validated assertion key goes through belief revision like `remember`: a conflict is
        disputed with a question unless the reviewer chose `change` (correction / change over time)."""
        if event.get("content") is None:
            from humanai.graph import SourceUnavailable
            raise SourceUnavailable(f"{event['id']}: the note's text expired or was deleted; nothing written")
        st = Statement(content=cand["statement"], scope=Scope(event["scope"]),
                       occurred_at=datetime.fromisoformat(event["occurred_at"]),
                       source_actor=SourceActor(event["source_actor"]), source_type=event["source_type"],
                       attribution=Attribution.model_validate(cand["attribution"]), evidence=cand["quote"],
                       tags=["extracted", cand["kind"]],
                       assertion=AssertionKey.model_validate(cand["assertion"]) if cand.get("assertion") else None,
                       change=change)
        rec = self._record(namespace, st, event["id"], n=cand["n"])
        key, sha = f"extract:{event['id']}:{cand['id']}", hashlib.sha256(event["content"].encode()).hexdigest()
        lock = (namespace, st.scope) if st.assertion else None
        with self._lock(lock):
            try:
                ack = self._resolve_and_commit(namespace, st, rec, key, sha)
            except Resurrection:
                ack = None
        if ack is None or (ack.memory_id and self.store.is_tombstoned(ack.memory_id)):
            return Ack(False, "deleted", memory_id=str(rec.id), event_id=event["id"], indexing=IndexingStatus.purged,
                       detail="this candidate's memory was deleted; it is not recreated")
        ack.event_id, ack.event_replayed = event["id"], ack.resolution == "replayed"
        ack.indexing = self._index_now([ack.memory_id] + ack.superseded + ack.disputed_with, namespace)
        return ack

    def meets(self, namespace: str, scope: Scope, a: AssertionKey) -> dict:
        """WP-23 review view: open direct memories this key would meet. `same`: same value (approval is a no-write
        duplicate); `conflicts`: competing values (approval disputes them, or supersedes on the reviewer's choice)."""
        rivals = self._rivals(namespace, scope, a)[2]
        return {"same": [str(r.id) for r in rivals if _same_value(r.assertion, a)],
                "conflicts": [{"memory_id": str(r.id), "value": r.assertion.value, "negated": r.assertion.negated,
                               "lifecycle": r.lifecycle.value} for r in rivals if not _same_value(r.assertion, a)]}

    def _rivals(self, ns: str, scope: Scope, a: AssertionKey, exclude=None):
        """(peers: same predicate, same_key: + same subject, rivals: + same qualifier) among open direct assertions;
        `exclude` (the record being written) keeps a retried write from meeting itself. WP-24: subjects meet in normal
        form, and every name of a merge group is the same subject."""
        names = self._group(ns, scope, a.subject)
        peers = [r for r in self.store.find_by_key(ns, scope, None, a.predicate)
                 if r.lifecycle in OPEN and r.attribution.mode == AttributionMode.direct and r.assertion
                 and r.id != exclude]
        same_key = [r for r in peers if norm_name(r.assertion.subject) in names]
        return peers, same_key, [r for r in same_key if r.assertion.qualifier == a.qualifier]

    # ---------- explicit remember ----------

    def remember(self, namespace: str, st: Statement, idempotency_key: str, client_key: bool = False) -> Ack:
        """`client_key`: the key was chosen by a client, so reusing it for other text or another scope is refused
        (SubmissionConflict) instead of silently returning the first result. Internal keys name a task step, and a
        retry whose text was generated again must keep replaying the first result."""
        ev = self.capture_event(namespace, st.scope, st.content, st.source_actor, st.source_type, st.occurred_at,
                               idempotency_key)
        if client_key and ev.event_replayed:
            self._same_submission(namespace, ev.event_id, st.scope, st.content, idempotency_key)
        rec = self._record(namespace, st, ev.event_id)
        key = (namespace, st.scope) if st.assertion else None
        with self._lock(key):
            try:
                ack = self._resolve_and_commit(namespace, st, rec, f"mem:{idempotency_key}")
            except Resurrection:
                return Ack(False, "deleted", memory_id=str(rec.id), event_id=ev.event_id, event_replayed=ev.event_replayed,
                           indexing=IndexingStatus.purged, detail="this capture was deleted; it is not recreated")
        ack.event_id, ack.event_replayed = ev.event_id, ev.event_replayed
        if ack.committed and ack.memory_id and self.store.is_tombstoned(ack.memory_id):
            return Ack(False, "deleted", memory_id=ack.memory_id, event_id=ev.event_id,
                       indexing=IndexingStatus.purged, detail="this capture was deleted; it is not recreated")
        ack.indexing = self._index_now([ack.memory_id] + ack.superseded + ack.disputed_with, namespace)
        return ack

    def _record(self, namespace: str, st: Statement, event_id: str, n: int = 0) -> MemoryRecord:
        status = epistemic_for(st)
        now = datetime.now(timezone.utc)
        return MemoryRecord(
            id=uuid.uuid5(_ID_NS, f"{namespace}|{event_id}|{n}"), record_version=1, namespace=namespace,
            scope=st.scope, kind=st.kind, content=st.content, questions=st.questions, entity_refs=st.entities, tags=st.tags,
            event_time=st.occurred_at, recorded_time=now, valid_from=st.valid_from,
            provenance={"source_actor": st.source_actor, "source_type": st.source_type,
                        "source_event_ids": [event_id], "source_memory_ids": st.sources,
                        "evidence_excerpt": st.evidence},
            epistemic_status=status,
            confidence=st.confidence if st.confidence is not None else min(1.0, 0.3 + 0.2 * AUTHORITY[status]),
            importance=st.importance, salience=st.importance, access={"access_count": 0},
            lifecycle=Lifecycle.active if status != EpistemicStatus.hypothetical else Lifecycle.candidate,
            revision={}, indexing={"content_version": 1, "status": "pending"},
            retention={"sensitivity": "normal", "protected": False}, attribution=st.attribution,
            assertion=st.assertion)

    def _resolve_and_commit(self, ns: str, st: Statement, rec: MemoryRecord, key: str, sha: str | None = None) -> Ack:
        """`sha`: the source event's text hash every create is guarded by (WP-20/23 extraction approval)."""
        a = rec.assertion
        if a is None or rec.attribution.mode != AttributionMode.direct:  # attributed content never competes
            w = self.store.create_memory(rec, idempotency_key=key, source_sha256=sha)
            return Ack(True, "replayed" if w.replayed else "non_assertive", w.record_id, w.version)
        peers, same_key, rivals = self._rivals(ns, st.scope, a, exclude=rec.id)
        if not rivals:
            w = self.store.create_memory(rec, idempotency_key=key, source_sha256=sha)
            how = ("refinement" if same_key else "different_subject" if peers else "new")
            return Ack(True, "replayed" if w.replayed else how, w.record_id, w.version)
        if dup := [r for r in rivals if _same_value(r.assertion, a)]:
            return Ack(True, "duplicate", str(dup[0].id), dup[0].record_version, detail="already known; not re-stored")
        new_auth = AUTHORITY[rec.epistemic_status]
        old_auth = max(AUTHORITY[r.epistemic_status] for r in rivals)
        if new_auth < old_auth:  # a weaker source never silently overwrites a stronger one
            new = rec.model_copy(update={"lifecycle": Lifecycle.disputed,
                                         "revision": rec.revision.model_copy(update={"contradicts": [r.id for r in rivals]})})
            w = self.store.commit_memories(ns, [new], [], idempotency_key=key, source_sha256=sha,
                                           via=self._via(ns, new, [], rivals))
            return Ack(True, "replayed" if w.replayed else "low_authority_disputed", w.record_id, w.version,
                       disputed_with=[str(r.id) for r in rivals], question=self._question(a, rivals),
                       detail="kept the stronger existing assertion active")
        if st.change in (RevisionKind.correction, RevisionKind.change_over_time):
            return self._supersede(ns, rec, rivals, st.change, key, sha=sha)
        new = rec.model_copy(update={"lifecycle": Lifecycle.disputed,
                                     "revision": rec.revision.model_copy(update={"contradicts": [r.id for r in rivals]})})
        olds = [(r.model_copy(update={"lifecycle": Lifecycle.disputed, "revision": r.revision.model_copy(
            update={"contradicts": list(dict.fromkeys(r.revision.contradicts + [rec.id]))})}), r.record_version)
            for r in rivals]
        w = self.store.commit_memories(ns, [new], olds, idempotency_key=key, source_sha256=sha,
                                       via=self._via(ns, new, [o for o, _ in olds], rivals))
        return Ack(True, "replayed" if w.replayed else "unresolved", w.record_id, w.version,
                   disputed_with=[str(r.id) for r in rivals], question=self._question(a, rivals))

    @staticmethod
    def _question(a: AssertionKey, rivals: list[MemoryRecord]) -> str:
        vals = "; ".join(sorted({("not " if r.assertion.negated else "") + r.assertion.value for r in rivals}))
        new = ("not " if a.negated else "") + a.value
        q = f" ({a.qualifier})" if a.qualifier else ""
        return f"For {a.subject} {a.predicate}{q}: is it '{new}' now, or still '{vals}'? Is one of them a correction?"

    def _supersede(self, ns: str, new: MemoryRecord, olds: list[MemoryRecord], kind: RevisionKind, key: str,
                   expected: dict[str, int] | None = None, sha: str | None = None) -> Ack:
        until = new.valid_from or new.event_time
        new = new.model_copy(update={
            "revision": new.revision.model_copy(update={"supersedes": [o.id for o in olds], "kind": kind}),
            "provenance": new.provenance.model_copy(update={"source_memory_ids": list(dict.fromkeys(
                [*new.provenance.source_memory_ids, *[o.id for o in olds]]))}),  # own sources kept (WP-15)
            "valid_from": new.valid_from or (until if kind == RevisionKind.change_over_time else None)})
        updates, disputes = [], []
        if expected and new.assertion and new.attribution.mode == AttributionMode.direct:
            # WP-32, a named record is corrected: the others open under its key still hold unless they agree
            for r in self._rivals(ns, new.scope, new.assertion, exclude=new.id)[2]:
                if str(r.id) not in expected and r.lifecycle != Lifecycle.candidate \
                        and not _same_value(r.assertion, new.assertion):
                    disputes.append(r)
            equal = [r for r in disputes if AUTHORITY[r.epistemic_status] >= AUTHORITY[new.epistemic_status]]
            if equal:  # a weaker claim stays disputed and never disputes the correction
                new = new.model_copy(update={"lifecycle": Lifecycle.disputed, "revision": new.revision.model_copy(
                    update={"contradicts": [r.id for r in equal]})})
        for o in olds:
            upd = {"lifecycle": Lifecycle.superseded,
                   "revision": o.revision.model_copy(update={"superseded_by": new.id, "kind": kind})}
            if kind == RevisionKind.change_over_time:
                upd["valid_to"] = max(until, o.valid_from) if o.valid_from else until
            updates.append((o.model_copy(update=upd), (expected or {}).get(str(o.id), o.record_version)))
        for r in disputes:
            if AUTHORITY[r.epistemic_status] <= AUTHORITY[new.epistemic_status]:
                updates.append((r.model_copy(update={"lifecycle": Lifecycle.disputed, "revision": r.revision.model_copy(
                    update={"contradicts": list(dict.fromkeys(r.revision.contradicts + [new.id]))})}), r.record_version))
        w = self.store.commit_memories(ns, [new], updates, idempotency_key=key, source_sha256=sha,
                                       via=self._via(ns, new, [u for u, _ in updates], olds + disputes))
        against = [r for r in disputes if r.id in new.revision.contradicts]
        return Ack(True, "replayed" if w.replayed else kind.value, w.record_id, w.version,
                   superseded=[str(o.id) for o in olds], disputed_with=[str(r.id) for r in against],
                   question=self._question(new.assertion, against) if against else None)

    # ---------- explicit correction of a known record ----------

    def correct(self, namespace: str, scopes: list[Scope], memory_id: str, content: str, expected_version: int,
                idempotency_key: str, value: str | None = None, kind: RevisionKind = RevisionKind.correction,
                source_actor: SourceActor = SourceActor.user, evidence: str | None = None,
                occurred_at: datetime | None = None, tags: list[str] | None = None,
                sources: list[str] | None = None, close: CommitmentClose | None = None,
                due_at: datetime | None = None, client: str | None = None, keep_value: bool = False,
                questions: list[str] | None = None) -> Ack:
        """Supersede `memory_id` at `expected_version` (VersionConflict if stale). Never edits history in place.
        `tags`/`sources` replace the old record's for the new version (WP-15 derived records: a new state or a
        rebuilt chapter cites its current sources).
        A reworded commitment keeps its due time unless `due_at` moves it. `close` ends it: the new version is an
        ordinary episode saying how it ended, so nothing is due or delivered any more.
        `questions` replaces the saved questions; None keeps them, since a corrected answer mostly answers the same ones.
        `client` is the authenticated client that sent it: `source_actor` alone cannot tell the user's own
        correction from one an assistant relayed (WP-30).
        The structured value (WP-32): `value` is what holds now; `keep_value` says the new text states the same
        value (a rewording by the service itself). With neither, the old value is cleared, because it may be the very
        thing that was wrong, and `cleared_value` reports it. An open conflict cannot be corrected that way: nobody
        could tell whether it is over."""
        source_type = f"correction:{client}" if client else "correction"
        old = self.store.get_memory(namespace, scopes, memory_id)
        if old is None:
            from humanai.graph import NotFound
            raise NotFound(str(memory_id))
        commitment = old.kind == MemoryKind.prospective
        if (close or due_at) and not commitment:
            raise ValueError(f"{memory_id} is not an open commitment: close and due_at apply only to one")
        kind_, tags_ = old.kind, old.tags if tags is None else tags
        due = (due_at or old.valid_from) if commitment else None
        if close:
            kind_, due, tags_ = MemoryKind.episodic, None, [*tags_, f"commitment:{CommitmentClose(close).value}"]
        when = occurred_at or datetime.now(timezone.utc)
        if value is not None and old.assertion is None:
            raise ValueError(f"{memory_id} has no stored value to replace: leave `value` out")
        assertion = old.assertion if keep_value else None
        if value is not None:
            assertion = old.assertion.model_copy(update={"value": value, "negated": False})
        cleared = old.assertion.value if old.assertion and assertion is None else None
        st = Statement(content=content, scope=old.scope, occurred_at=when, kind=kind_, source_actor=source_actor,
                       source_type=source_type, attribution=old.attribution, assertion=assertion, change=kind,
                       evidence=evidence, entities=old.entity_refs, tags=tags_, valid_from=due,
                       importance=old.importance, sources=[] if sources is None else sources,
                       questions=old.questions if questions is None else questions)
        with self._lock((namespace, old.scope) if old.assertion else None):
            if cleared and not close and old.lifecycle in (Lifecycle.active, Lifecycle.disputed) \
                    and self._contradicted(namespace, old):
                a = old.assertion
                raise ValueError(f"{memory_id} is in an open conflict over {a.subject} {a.predicate}: send `value`, "
                                 f"what holds now (it stored {a.value!r})")
            ev = self.capture_event(namespace, old.scope, content, source_actor, source_type, when, idempotency_key)
            rec = self._record(namespace, st, ev.event_id)
            if AUTHORITY[rec.epistemic_status] < AUTHORITY[old.epistemic_status] and not close:
                ack = self._resolve_and_commit(namespace, st, rec, f"mem:{idempotency_key}")
            else:
                ack = self._supersede(namespace, rec, [old], kind, f"mem:{idempotency_key}",
                                      expected={str(old.id): expected_version})
        ack.event_id, ack.cleared_value = ev.event_id, cleared
        for mid in [ack.memory_id] + ack.superseded:
            self._invalidate(namespace, mid)
        ack.indexing = self._index_now([ack.memory_id] + ack.superseded + ack.disputed_with, namespace)
        return ack

    def _contradicted(self, ns: str, r: MemoryRecord) -> bool:
        """Does an open record still disagree with this one? Every dispute meets on the key, in either direction."""
        return any(x.id in r.revision.contradicts or r.id in x.revision.contradicts
                   for x in self._rivals(ns, r.scope, r.assertion, exclude=r.id)[2])

    # ---------- deletion ----------

    def delete(self, namespace: str, memory_id: str, idempotency_key: str) -> Ack:
        """Hide immediately (canonical node removed + tombstone, source text scrubbed, one transaction),
        then purge derived rows and registered caches. A failed purge is reported, never hidden."""
        w = self.store.delete_memory(namespace, str(memory_id), idempotency_key=f"del:{idempotency_key}")
        if not w.replayed:
            self._ledger_append({"id": str(memory_id), "namespace": namespace, "record_type": "memory",
                                 "last_version": w.version - 1, "deleted_at": datetime.now(timezone.utc).isoformat()})
        purged = IndexingStatus.pending
        detail = "canonical deleted; vector purge pending (projector will apply the delete event)"
        if self.index is not None:
            from humanai.projector import PROJECTION_LOCK
            try:
                with PROJECTION_LOCK:
                    self.index.delete(str(memory_id))
                purged, detail = IndexingStatus.purged, ("canonical deleted; vector rows purged; the text is cleared from "
                                                   "the data files within minutes (backups keep it)")
            except Exception as e:
                log.exception("delete: vector rows of %s not purged; the projector retries", memory_id)
                detail = f"canonical deleted; vector purge failed ({type(e).__name__}: {e}); projector will retry"
        self._invalidate(namespace, str(memory_id))
        return Ack(True, "deleted", str(memory_id), w.version, indexing=purged, detail=detail)

    def _ledger_append(self, entry: dict) -> None:
        """After the canonical commit (never before: a failed delete must not be replayed on restore). A crash in
        between is reconciled from the graph's tombstones at the next backup (`backup.reconcile_ledger`)."""
        if self.deletion_ledger is not None:
            self.deletion_ledger.parent.mkdir(parents=True, exist_ok=True)
            with open(self.deletion_ledger, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, sort_keys=True) + "\n")

    def apply_deletions(self, entries: list[dict]) -> dict[str, int]:
        """Restore (SPEC 4): reapply a deletion ledger. A record that came back with an old backup is deleted again
        (hidden, purged, tombstoned); a missing tombstone is re-created so replays cannot resurrect it."""
        out = {"deleted_again": 0, "tombstones_added": 0, "already": 0}
        for e in entries:
            if self.store.get_memory(e["namespace"], list(Scope), e["id"]) is not None:
                self.delete(e["namespace"], e["id"], f"restore-ledger:{e['id']}")
                out["deleted_again"] += 1
            elif self.store.ensure_tombstone(e):
                out["tombstones_added"] += 1
            else:
                out["already"] += 1
        return out

    def import_namespace(self, namespace: str, memories: list[MemoryRecord], events: list[dict], goals: list,
                         goal_versions: list, tombstones: list[dict], aliases: list[dict] = ()) -> dict:
        """JSON import (WP-18): records keep ids and versions (store rules: absent -> created, older local ->
        replaced, deleted ids never written), then the export's deletions are applied here like a restore's deletion
        ledger, so a record deleted at the source is deleted here too. Explicit imports are indexed now."""
        written = self.store.import_records(namespace, memories, events, goals, goal_versions, aliases)
        deletions = self.apply_deletions([{**t, "namespace": namespace} for t in tombstones])
        for mid in written["memory"]:
            self._invalidate(namespace, mid)
        indexing = self._index_now(written["memory"], namespace) if written["memory"] else None
        return {"written": written, "deletions": deletions, "indexing": indexing.value if indexing else None}

    # ---------- entity matching (WP-24, decisions.md #64): operator merges as reversible aliases ----------

    def _group(self, ns: str, scope: Scope, name: str) -> set[str]:
        """Every name (normal form) of `name`'s merge group: its canonical name and the names merged into it.
        ponytail: reads all active aliases of the namespace/scope per call; a lookup by name if they number thousands."""
        n, als = norm_name(name), self.store.aliases(ns, scope)
        c = next((a.canonical for a in als if a.alias == n), n)
        return {c} | {a.alias for a in als if a.canonical == c}

    def _via(self, ns: str, new: MemoryRecord, updated: list[MemoryRecord], rivals: list[MemoryRecord]) -> list:
        """VIA_ALIAS links for a write whose rivals sit under another name of the merge group: each updated record
        across names (its prior state is read in the transaction), and the new record with the state it would have
        without those rivals. Empty when every rival has the new record's own name, or the record has no key (a
        correction of a keyless record)."""
        if new.assertion is None:
            return []
        s = norm_name(new.assertion.subject)
        cross = {r.id: norm_name(r.assertion.subject) for r in [*rivals, *updated]
                 if r.assertion and norm_name(r.assertion.subject) != s}
        if not cross:
            return []
        members = {a.alias: str(a.id) for a in self.store.aliases(ns, new.scope)}

        def ids(*names: str) -> list[str]:
            return sorted({members[n] for n in names if n in members})
        via = [(str(r.id), ids(s, cross[r.id]), None) for r in updated if r.id in cross]
        rv = new.revision
        sup = [x for x in rv.supersedes if x not in cross]
        con = [x for x in rv.contradicts if x not in cross]
        life = new.lifecycle if new.lifecycle not in OPEN[:2] else Lifecycle.disputed if con else Lifecycle.active
        prior = {"lifecycle": life.value, "valid_to": None, "revision": rv.model_copy(update={
            "supersedes": sup, "contradicts": con, "kind": rv.kind if sup else None}).model_dump(mode="json")}
        return via + [(str(new.id), ids(s, *cross.values()), prior)]

    def aliases(self, namespace: str, scope: Scope | None = None, active_only: bool = False) -> list[EntityAlias]:
        return self.store.aliases(namespace, scope, active_only)

    def merge(self, namespace: str, scope: Scope, alias: str, canonical: str, apply: bool = False,
              reason: str | None = None, idempotency_key: str | None = None) -> MergePreview:
        """Merge the name `alias` into `canonical` (or into its canonical, if it is itself an alias). Without `apply` a
        dry run that writes nothing. Applying commits the alias and, in the same transaction, marks the competing
        values under the two names disputed (a stronger source is never disputed by a weaker one); a same-value pair is
        left as it is. A merge never supersedes. Replaying `idempotency_key` returns the original merge."""
        scope = Scope(scope)
        a_n, c_n = norm_name(alias), norm_name(canonical)
        aid = uuid.uuid5(_ID_NS, f"alias|{namespace}|{idempotency_key}") if idempotency_key else uuid.uuid4()
        with self._lock((namespace, scope)):
            if apply and idempotency_key and (done := self.store.get_alias(namespace, str(aid))):
                return MergePreview(action="merge", applied=True, replayed=True, alias=done)
            als = {x.alias: x for x in self.store.aliases(namespace, scope)}
            target = als[c_n].canonical if c_n in als else c_n
            if a_n == target:
                raise InvalidMerge(f"{alias!r} and {canonical!r} are already the same subject")
            if a_n == "user":
                raise InvalidMerge("'user' (the author) can only be the name merged into, never the alias")
            if a_n in als:
                raise InvalidMerge(f"{a_n!r} is already merged into {als[a_n].canonical!r} (alias {als[a_n].id}); "
                                   "unmerge it first")
            if any(x.canonical == a_n for x in als.values()):
                raise InvalidMerge(f"other names are merged into {a_n!r}: unmerge them first, or merge {target!r} "
                                   f"into {a_n!r}")
            side_c = {target} | {x.alias for x in als.values() if x.canonical == target}
            recs = self.store.subject_records(namespace, scope, {a_n} | side_c)
            conflicts, same, updates = self._merge_plan(recs, a_n, target)
            counts = {n: sum(norm_name(r.assertion.subject) == n for r in recs) for n in sorted({a_n} | side_c)}
            notes = ([f"merging into 'user' (the author): facts about {a_n!r} become facts about you"]
                     if target == "user" else [])
            notes += [f"no open assertions under {a_n!r} yet"] if not counts[a_n] else []
            new = EntityAlias(id=aid, namespace=namespace, scope=scope, alias=a_n, canonical=target, version=1,
                              lifecycle="active", reason=reason, created_at=datetime.now(timezone.utc))
            out = MergePreview(action="merge", applied=False, alias=new, memories=counts, conflicts=conflicts,
                               same=same, notes=notes)
            if not apply:
                return out
            w = self.store.commit_memories(namespace, [], updates, alias=new,
                                           idempotency_key=f"merge:{idempotency_key}" if idempotency_key else None,
                                           via=[(str(r.id), [str(aid)], None) for r, _ in updates])
        ids = [str(r.id) for r, _ in updates]
        for mid in ids:
            self._invalidate(namespace, mid)
        self._index_now(ids, namespace)
        return out.model_copy(update={"applied": True, "replayed": w.replayed})

    def _merge_plan(self, recs: list[MemoryRecord], a_n: str, target: str):
        """Per key (predicate + qualifier) held under both sides: a conflict when values differ, else `same`. A record
        is disputed when the other side holds a different value from a source at least as strong."""
        groups: dict[tuple, list[MemoryRecord]] = defaultdict(list)
        for r in recs:
            groups[(norm_name(r.assertion.predicate), r.assertion.qualifier)].append(r)
        conflicts, same, updates = [], [], []
        for (p, q), rs in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
            left = [r for r in rs if norm_name(r.assertion.subject) == a_n]
            right = [r for r in rs if norm_name(r.assertion.subject) != a_n]
            if not left or not right:
                continue
            vals = sorted({("not " if r.assertion.negated else "") + r.assertion.value for r in rs})
            if all(_same_value(x.assertion, y.assertion) for x in left for y in right):
                same.append(MergeConflict(predicate=p, qualifier=q, values=vals))
                continue
            hit = []
            for r, other in [(r, right) for r in left] + [(r, left) for r in right]:
                contra = [x for x in other if not _same_value(x.assertion, r.assertion)]
                if any(AUTHORITY[x.epistemic_status] >= AUTHORITY[r.epistemic_status] for x in contra):
                    hit.append(r)
                    updates.append((r.model_copy(update={"lifecycle": Lifecycle.disputed, "revision": r.revision.model_copy(
                        update={"contradicts": list(dict.fromkeys(r.revision.contradicts + [x.id for x in contra]))})}),
                        r.record_version))
            qq = f" ({q})" if q else ""
            conflicts.append(MergeConflict(predicate=p, qualifier=q, values=vals, memory_ids=[r.id for r in hit],
                                           question=f"For {target} {p}{qq}: is it " + " or ".join(map(repr, vals))
                                           + "? Is one of them a correction or an older value?"))
        return conflicts, same, updates

    def unmerge(self, namespace: str, alias_id: str, apply: bool = False) -> MergePreview:
        """Revoke a merge. Without `apply` a dry run listing what would be restored. Applying revokes the alias (a new
        version) and returns every record the alias changed to its state from before, unless something else changed
        it since (`changed_since`: listed, left alone). An already revoked alias is reported, not an error."""
        from humanai.graph import NotFound
        a = self.store.get_alias(namespace, str(alias_id))
        if a is None:
            raise NotFound(str(alias_id))
        if a.lifecycle != "active":
            return MergePreview(action="unmerge", applied=True, replayed=True, alias=a, notes=["already revoked"])
        with self._lock((namespace, a.scope)):
            if not apply:
                links = self.store.alias_links(namespace, str(alias_id))
                return MergePreview(action="unmerge", applied=False, alias=a,
                                    restored=[x["memory_id"] for x in links if x["current"] == x["linked"]],
                                    changed_since=[x["memory_id"] for x in links if x["current"] != x["linked"]])
            w, restored, changed = self.store.revoke_alias(namespace, str(alias_id),
                                                           idempotency_key=f"unmerge:{alias_id}")
        for mid in restored:
            self._invalidate(namespace, mid)
        self._index_now(restored, namespace)
        return MergePreview(action="unmerge", applied=True, replayed=w.replayed, restored=restored,
                            changed_since=changed, alias=self.store.get_alias(namespace, str(alias_id)))

    def suggest(self, namespace: str, scope: Scope, name: str | None = None) -> list[dict]:
        """Possibly-same names, never merged (decisions.md #64 2A): one name's words begin the other's, with the same
        type prefix (`person:sam` / `person:sam_lee`). Among the most recent [entity] suggest_subjects_max subject
        names; with `name`, only pairs with that name (stored or not). `user` and already merged pairs are skipped."""
        rows = self.store.subject_names(namespace, scope, self.s.entity.suggest_subjects_max)
        counts = {r["name"]: r["n"] for r in rows}
        canon = {a.alias: a.canonical for a in self.store.aliases(namespace, scope)}

        def starts(short: str, long: str) -> bool:
            ps, _, ws = short.rpartition(":")
            pl, _, wl = long.rpartition(":")
            a, b = ws.split("_"), wl.split("_")
            return ps == pl and len(a) < len(b) and b[:len(a)] == a
        if name is not None:
            n = norm_name(name)
            pairs = [(n, m) for m in counts if m != n]
        else:  # ponytail: every pair, O(n^2) over at most suggest_subjects_max names
            names = list(counts)
            pairs = [(x, y) for i, x in enumerate(names) for y in names[i + 1:]]
        out = []
        for x, y in pairs:
            if "user" in (x, y) or canon.get(x, x) == canon.get(y, y) or not (starts(x, y) or starts(y, x)):
                continue
            if name is None and starts(y, x):
                x, y = y, x
            out.append({"name": x, "possibly_same_as": y, "memories": {x: counts.get(x, 0), y: counts.get(y, 0)}})
        return out

    # ---------- retention (WP-12, SPEC 5.1): the policy lives in `humanai.retention`; writes come through here ----------

    def archive(self, namespace: str, memory_id: str, expected_version: int, reason: str, idempotency_key: str) -> Ack:
        """Out of ordinary recall, history kept. Raises graph.Protected if a protection holds at commit time."""
        w = self.store.archive_memory(namespace, str(memory_id), expected_version, reason,
                                      idempotency_key=f"archive:{idempotency_key}")
        self._invalidate(namespace, str(memory_id))
        return Ack(True, "replayed" if w.replayed else "archived", w.record_id, w.version, detail=reason)

    def archived(self, namespace: str, scopes: list[Scope], limit: int) -> list[MemoryRecord]:
        return self.store.archived_memories(namespace, scopes, limit)

    def unarchive(self, namespace: str, scopes: list[Scope], memory_id: str, expected_version: int,
                  idempotency_key: str, at: datetime | None = None) -> Ack:
        """Back into ordinary recall as a new version; its age restarts at `at`. Raises graph.Protected if it is not
        archived or an open record now holds its assertion key (correct that record instead)."""
        from humanai.graph import NotFound, Protected
        rec = self.store.get_memory(namespace, scopes, memory_id)
        if rec is None:
            raise NotFound(str(memory_id))
        a = rec.assertion if rec.attribution.mode == AttributionMode.direct else None
        with self._lock((namespace, rec.scope) if a else None):
            if a and (rivals := self._rivals(namespace, rec.scope, a, exclude=rec.id)[2]):
                raise Protected(str(memory_id), [f"{r.id} now answers {a.subject} {a.predicate}" for r in rivals])
            w = self.store.unarchive_memory(namespace, str(memory_id), expected_version,
                                            at or datetime.now(timezone.utc), idempotency_key=f"unarchive:{idempotency_key}")
        self._invalidate(namespace, str(memory_id))
        return Ack(True, "replayed" if w.replayed else "unarchived", w.record_id, w.version,
                   indexing=self._index_now([str(memory_id)], namespace))

    def pin(self, namespace: str, scopes: list[Scope], memory_id: str, pinned: bool, expected_version: int,
            idempotency_key: str) -> Ack:
        """User pinning (retention.protected): protects from automatic archive/expiry, never from explicit deletion."""
        from humanai.graph import NotFound
        rec = self.store.get_memory(namespace, scopes, memory_id)
        if rec is None:
            raise NotFound(str(memory_id))
        new = rec.model_copy(update={"retention": rec.retention.model_copy(update={"protected": pinned})})
        w = self.store.update_memory(new, expected_version, idempotency_key=f"pin:{idempotency_key}")
        self._invalidate(namespace, str(memory_id))
        return Ack(True, "replayed" if w.replayed else ("pinned" if pinned else "unpinned"), w.record_id, w.version)

    def set_questions(self, namespace: str, scopes: list[Scope], memory_id: str, questions: list[str],
                      expected_version: int, idempotency_key: str) -> Ack:
        """Replace the questions saved with a memory (WP-36). Its content and history stay as they are."""
        from humanai.graph import NotFound
        rec = self.store.get_memory(namespace, scopes, memory_id)
        if rec is None:
            raise NotFound(str(memory_id))
        new = rec.model_copy(update={"questions": questions, "contract_version": 3})  # the store validates it
        w = self.store.update_memory(new, expected_version, idempotency_key=f"questions:{idempotency_key}")
        self._invalidate(namespace, str(memory_id))
        return Ack(True, "replayed" if w.replayed else "questions_set", w.record_id, w.version,
                   indexing=self._index_now([str(memory_id)], namespace))

    def without_questions(self, namespace: str, scopes: list[Scope], limit: int) -> list[MemoryRecord]:
        return self.store.without_questions(namespace, scopes, limit)

    def record_access(self, namespaces: list[str], memory_ids: list[str], at: datetime | None = None) -> int:
        """A useful recall updates access metadata only; it never raises confidence or adds support (SPEC 5.1)."""
        return self.store.touch_access(namespaces, memory_ids, at or datetime.now(timezone.utc)) if memory_ids else 0

    def expire_trace(self, namespace: str, event_id: str, reason: str, idempotency_key: str) -> Ack:
        w = self.store.expire_event(namespace, event_id, reason, idempotency_key=f"expire:{idempotency_key}")
        return Ack(True, "replayed" if w.replayed else "expired", event_id=w.record_id, detail=reason)

    def compact_projection_log(self, acked_before: datetime, limit: int) -> int:
        return self.store.compact_outbox(acked_before, limit)

    # ---------- reads used by acknowledgements and tests ----------

    def commit_goal(self, goal, expected_version: int | None, idempotency_key: str | None = None):
        """Canonical goal write (the single door, SPEC 3.2); validation and executive rules live in `goals`."""
        return self.store.upsert_goal(goal, expected_version, idempotency_key)

    def indexing_status(self, namespace: str, memory_id: str) -> IndexingStatus:
        rec = self.store.get_memories(namespace, list(Scope), [memory_id]).get(str(memory_id))
        if rec is None:
            return IndexingStatus.purged if self.store.is_tombstoned(memory_id) else IndexingStatus.pending
        if self.index is None:
            return IndexingStatus.pending
        try:
            got = self.index.indexed_versions([str(memory_id)]).get(str(memory_id))
        except Exception:
            log.exception("index state of %s could not be read", memory_id)
            return IndexingStatus.failed
        return IndexingStatus.indexed if got == rec.record_version else IndexingStatus.pending

    def history(self, namespace: str, scopes: list[Scope], memory_id: str) -> list[MemoryRecord]:
        """Revision lineage oldest -> newest through supersedes/superseded_by links."""
        start = self.store.get_memory(namespace, scopes, memory_id)
        if start is None:
            return []
        chain, seen = [start], {start.id}
        cur = start
        while cur.revision.supersedes:
            prev = self.store.get_memory(namespace, scopes, cur.revision.supersedes[0])
            if prev is None or prev.id in seen:
                break
            chain.insert(0, prev)
            seen.add(prev.id)
            cur = prev
        cur = start
        while cur.revision.superseded_by:
            nxt = self.store.get_memory(namespace, scopes, cur.revision.superseded_by)
            if nxt is None or nxt.id in seen:
                break
            chain.append(nxt)
            seen.add(nxt.id)
            cur = nxt
        return chain

    def current(self, namespace: str, scope: Scope, subject: str, predicate: str,
                qualifier: str | None = None) -> list[MemoryRecord]:
        """Active direct assertions for a key (any name of the subject's merge group); a qualified situation falls back
        to the general value."""
        recs = [r for r in self.store.find_by_key(namespace, scope, self._group(namespace, scope, subject), predicate)
                if r.lifecycle in (Lifecycle.active, Lifecycle.disputed) and r.attribution.mode == AttributionMode.direct]
        exact = [r for r in recs if r.assertion.qualifier == qualifier]
        return exact or [r for r in recs if r.assertion.qualifier is None]

    # ---------- helpers ----------

    def _lock(self, key):
        if key is None:
            return threading.Lock()  # nothing to serialize
        with self._locks_guard:
            return self._locks[key]

    def _invalidate(self, namespace: str, memory_id: str | None) -> None:
        if memory_id:
            for fn in self.invalidators:
                fn(namespace, memory_id)

    def _index_now(self, ids: list[str | None], namespace: str) -> IndexingStatus:
        """Explicit captures are indexed in the foreground when an index is attached; the outbox event
        is then a no-op for the projector (version guard). Returns the primary record's status."""
        ids = [i for i in ids if i]
        if not ids or self.index is None or self.embedder is None:
            return IndexingStatus.pending
        from humanai.projector import PROJECTION_LOCK, build_rows
        try:
            recs = self.store.get_memories(namespace, list(Scope), ids)
            with PROJECTION_LOCK:
                self.index.upsert_many([(str(r.id), r.record_version, build_rows(self.s, r, self.embedder))
                                        for r in recs.values()])
        except Exception:
            log.exception("indexing of %s failed; the projector retries", ", ".join(ids))
            return IndexingStatus.failed  # canonical commit stands; the projector retries from the outbox
        return self.indexing_status(namespace, ids[0])
