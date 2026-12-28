"""MCP companion tool inputs/outputs (SPEC 9).

Namespace is never a tool argument: it comes from the authenticated client profile.
A `scope` argument may only narrow the profile's allowed scopes. `None` limits mean
"use the settings default".
"""
from __future__ import annotations

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from .cognition import PendingRequest, PublicationState, TaskState
from .core import (AssertionKey, Attribution, Contract, EvidenceId, Goal, GoalStatus, IndexingStatus, MemoryKind,
                   MAX_QUESTIONS, MemoryRecord, NonEmpty, Question, Scope, SourceActor, Unit, UtcDatetime)


class TimeRange(Contract):
    start: UtcDatetime | None = None
    end: UtcDatetime | None = None

    @model_validator(mode="after")
    def _check(self) -> TimeRange:
        if self.start and self.end and self.end < self.start:
            raise ValueError("end precedes start")
        return self


class ContextItem(Contract):
    memory_id: UUID
    record_version: int = Field(ge=1)
    kind: MemoryKind
    content: str
    reason: NonEmpty
    source: str | None = None  # the assistant that relayed or recorded it; None = no assistant in between
    score: float


class Conflict(Contract):
    memory_ids: list[UUID] = Field(min_length=2)
    description: NonEmpty


class GoalSummary(Contract):
    goal_id: UUID
    description: str
    status: GoalStatus


class ContextGetIn(Contract):
    contract_version: Literal[1] = 1
    query: NonEmpty
    scope: Scope | None = None
    token_budget: int | None = Field(default=None, gt=0)


class ContextGetOut(Contract):
    contract_version: Literal[2] = 2
    items: list[ContextItem]
    conflicts: list[Conflict]
    goals: list[GoalSummary]
    continuity: str  # short working-self projection
    evidence_ids: list[EvidenceId]
    token_count: int = Field(ge=0)
    degraded: list[str] = []  # missing capabilities, if any


class MemorySearchIn(Contract):
    contract_version: Literal[1] = 1
    query: NonEmpty
    kinds: list[MemoryKind] | None = None
    scope: Scope | None = None
    time_range: TimeRange | None = None
    limit: int | None = Field(default=None, gt=0)


class SearchHit(Contract):
    record: MemoryRecord
    score: float
    reason: NonEmpty


class SearchMode(StrEnum):
    exact = "exact"
    ann = "ann"
    lexical_only = "lexical_only"


class MemorySearchOut(Contract):
    contract_version: Literal[1] = 1
    hits: list[SearchHit]
    mode: SearchMode
    degraded: list[str] = []


class MemoryGetIn(Contract):
    contract_version: Literal[1] = 1
    ids: list[UUID] = Field(min_length=1)


class MemoryGetOut(Contract):
    """Out-of-scope IDs appear in `not_found`, indistinguishable from absent ones."""
    contract_version: Literal[1] = 1
    records: list[MemoryRecord]
    not_found: list[UUID]


class ExperienceEvent(Contract):
    content: NonEmpty
    occurred_at: UtcDatetime
    source_actor: SourceActor
    kind_hint: MemoryKind | None = None
    scope: Scope | None = None
    evidence: str | None = None
    tags: list[str] = []
    attribution: Attribution | None = None  # None = direct statement by source_actor about the user
    assertion: AssertionKey | None = None  # structured key enables belief revision for explicit capture
    due_at: UtcDatetime | None = None  # prospective (commitment) only: when it comes due
    importance: Unit | None = Field(default=None, description="0 to 1. Leave out for an ordinary note, which is kept. "
                                    "Below 0.5: a passing note that may be archived after about two unused months.")
    questions: list[Question] = Field(default=[], max_length=MAX_QUESTIONS, description="One to three short questions "
                                      "this answers, in the words someone would later ask with, not the words of "
                                      "`content`. They help search find it.")

    @model_validator(mode="after")
    def _due(self) -> ExperienceEvent:
        if self.due_at is not None and self.kind_hint != MemoryKind.prospective:
            raise ValueError("due_at needs kind_hint prospective (a commitment)")
        return self


class ExperienceRecordIn(Contract):
    contract_version: Literal[5] = 5
    event: ExperienceEvent
    idempotency_key: NonEmpty


class ExperienceRecordOut(Contract):
    contract_version: Literal[2] = 2
    event_id: UUID
    memory_ids: list[UUID]
    indexing_status: IndexingStatus
    extraction_pending: bool  # true when no reasoner is configured
    replayed: bool  # idempotency key seen before; original result returned
    disputed_with: list[UUID] = []  # open memories that state another value for the same assertion
    question: str | None = None  # what to ask the user to settle it


class CommitmentClose(StrEnum):
    completed = "completed"
    cancelled = "cancelled"


class MemoryCorrectIn(Contract):
    contract_version: Literal[4] = 4
    memory_id: UUID
    correction: NonEmpty
    evidence: str | None = None
    value: NonEmpty | None = Field(default=None, description="Only for a memory with an assertion: the value that holds "
                                   "now. Left out, the old value is cleared.")
    expected_version: int = Field(ge=1)
    close: CommitmentClose | None = None  # commitment only: it is done or dropped; `correction` says how it ended
    due_at: UtcDatetime | None = None  # commitment only: move it; None keeps the current due time
    questions: list[Question] | None = Field(default=None, max_length=MAX_QUESTIONS, description="Questions the "
                                             "corrected memory answers. Left out, the old ones are kept.")

    @model_validator(mode="after")
    def _close_or_move(self) -> MemoryCorrectIn:
        if self.close is not None and self.due_at is not None:
            raise ValueError("a closed commitment has no due_at")
        return self


class MemoryCorrectOut(Contract):
    contract_version: Literal[2] = 2
    memory_id: UUID  # the new record
    supersedes: UUID | None  # None: a stronger source still holds, so the correction was kept beside it
    record_version: int = Field(ge=1)
    indexing_status: IndexingStatus
    cleared_value: str | None = None  # the old structured value, dropped because no new one was given
    disputed_with: list[UUID] = []  # open memories that state another value for the same assertion
    question: str | None = None  # what to ask the user to settle it


class GoalUpsertIn(Contract):
    contract_version: Literal[1] = 1
    goal: Goal
    expected_version: int | None = Field(default=None, ge=1)  # None = create


class GoalUpsertOut(Contract):
    contract_version: Literal[1] = 1
    goal_id: UUID
    version: int = Field(ge=1)


class GoalStatusIn(Contract):
    contract_version: Literal[1] = 1
    goal_id: UUID


class GoalStatusOut(Contract):
    contract_version: Literal[1] = 1
    goal: Goal
    ready: bool
    blocked_reasons: list[str]
    unblock_hints: list[str]


class OutcomeKind(StrEnum):
    success = "success"
    failure = "failure"
    partial = "partial"
    cancelled = "cancelled"


class OutcomeResult(Contract):
    outcome: OutcomeKind
    summary: NonEmpty
    exit_status: int | None = None


class OutcomeRecordIn(Contract):
    contract_version: Literal[1] = 1
    run_id: NonEmpty
    result: OutcomeResult
    evidence: list[EvidenceId] = []
    idempotency_key: NonEmpty


class OutcomeRecordOut(Contract):
    contract_version: Literal[1] = 1
    outcome_id: UUID
    episode_id: UUID | None = None
    publication: PublicationState
    replayed: bool


class Limits(Contract):
    max_tokens: int | None = Field(default=None, gt=0)
    max_seconds: float | None = Field(default=None, gt=0)
    max_usd: float | None = Field(default=None, ge=0)


class CognitionRequestIn(Contract):
    contract_version: Literal[1] = 1
    objective: NonEmpty
    scope: Scope | None = None
    limits: Limits | None = None


class CognitionRequestOut(Contract):
    contract_version: Literal[1] = 1
    task_id: UUID
    state: TaskState


class CognitionStatusIn(Contract):
    contract_version: Literal[1] = 1
    task_id: UUID


class CognitionStatusOut(Contract):
    contract_version: Literal[1] = 1
    task_id: UUID
    state: TaskState
    publication: PublicationState
    pending_request: PendingRequest | None = None
    act_result_ids: list[UUID] = []
    summary: str | None = None


class CognitionCancelIn(Contract):
    contract_version: Literal[1] = 1
    task_id: UUID


class CognitionCancelOut(Contract):
    contract_version: Literal[1] = 1
    task_id: UUID
    state: TaskState


MCP_TOOLS: dict[str, tuple[type[Contract], type[Contract]]] = {
    "context_get": (ContextGetIn, ContextGetOut),
    "memory_search": (MemorySearchIn, MemorySearchOut),
    "memory_get": (MemoryGetIn, MemoryGetOut),
    "experience_record": (ExperienceRecordIn, ExperienceRecordOut),
    "memory_correct": (MemoryCorrectIn, MemoryCorrectOut),
    "goal_upsert": (GoalUpsertIn, GoalUpsertOut),
    "goal_status": (GoalStatusIn, GoalStatusOut),
    "outcome_record": (OutcomeRecordIn, OutcomeRecordOut),
    "cognition_request": (CognitionRequestIn, CognitionRequestOut),
    "cognition_status": (CognitionStatusIn, CognitionStatusOut),
    "cognition_cancel": (CognitionCancelIn, CognitionCancelOut),
}
