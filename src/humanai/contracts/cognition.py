"""Cognition contracts (SPEC 7.3), task/run states, pending requests and provider events (SPEC 9)."""
from __future__ import annotations

from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .core import Contract, EvidenceId, NonEmpty, Scope, Signed, Unit, UtcDatetime


class StimulusKind(StrEnum):
    user_turn = "user_turn"
    tool_result = "tool_result"
    timer = "timer"
    correction = "correction"
    commitment_due = "commitment_due"
    authorized_task = "authorized_task"


class ActType(StrEnum):
    retrieve_context = "retrieve_context"
    inspect_conflict = "inspect_conflict"
    clarify = "clarify"
    respond = "respond"
    record_memory = "record_memory"
    consolidate = "consolidate"
    reflect_on_outcome = "reflect_on_outcome"
    propose_procedure = "propose_procedure"
    plan_goal = "plan_goal"
    execute_authorized_task = "execute_authorized_task"
    defer = "defer"


class Cost(Contract):
    tokens: int = Field(ge=0)
    seconds: float = Field(ge=0)
    usd: float = Field(ge=0)


class Stimulus(Contract):
    contract_version: Literal[1] = 1
    id: UUID
    kind: StimulusKind
    namespace: NonEmpty
    scope: Scope
    occurred_at: UtcDatetime
    content: str
    source_refs: list[str] = []


class CognitiveProposal(Contract):
    contract_version: Literal[1] = 1
    id: UUID
    act: ActType
    target_goal_id: UUID | None = None
    scope: Scope
    reason: NonEmpty
    source_evidence_ids: list[EvidenceId] = []
    expected_benefit: Unit
    estimated_cost: Cost
    preconditions: list[str] = []
    required_capabilities: list[str] = []
    completion_criterion: NonEmpty


class ExecutionPolicy(Contract):
    timeout_seconds: float = Field(gt=0)
    max_attempts: int = Field(ge=1)
    idempotent: bool


class PlanStep(Contract):
    step_id: NonEmpty
    proposal: CognitiveProposal
    depends_on: list[str] = []
    expected_output: NonEmpty
    completion_checks: list[NonEmpty] = Field(min_length=1)
    execution_policy: ExecutionPolicy


class CognitivePlan(Contract):
    contract_version: Literal[1] = 1
    id: UUID
    stimulus_id: UUID
    steps: list[PlanStep] = Field(min_length=1)
    budget_reservation: Cost
    deadline: UtcDatetime | None = None
    stop_conditions: list[NonEmpty] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> CognitivePlan:
        ids = [s.step_id for s in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate step_id")
        graph = {s.step_id: s.depends_on for s in self.steps}
        unknown = {d for deps in graph.values() for d in deps} - set(ids)
        if unknown:
            raise ValueError(f"unknown step dependencies: {sorted(unknown)}")
        try:
            tuple(TopologicalSorter(graph).static_order())
        except CycleError as e:
            raise ValueError(f"dependency cycle: {e.args[1]}") from None
        return self


class ActStatus(StrEnum):
    succeeded = "succeeded"
    failed = "failed"
    skipped = "skipped"
    waiting = "waiting"
    deferred = "deferred"


class ReceiptKind(StrEnum):
    memory_commit = "memory_commit"
    retrieval = "retrieval"
    tool_run = "tool_run"
    provider_run = "provider_run"
    message_delivery = "message_delivery"
    schedule = "schedule"
    plan = "plan"


class Receipt(Contract):
    id: NonEmpty
    kind: ReceiptKind
    ref: NonEmpty
    exit_status: int | None = None
    output_hash: str | None = None
    recorded_at: UtcDatetime


class StateChange(Contract):
    target: NonEmpty
    change: NonEmpty
    evidence_id: EvidenceId | None = None


class ActResult(Contract):
    """`succeeded` requires a receipt (no claim without a receipt); `defer` never succeeds."""
    contract_version: Literal[1] = 1
    id: UUID
    proposal_id: UUID
    act: ActType
    operation: NonEmpty
    status: ActStatus
    receipt: Receipt | None = None
    evidence_ids: list[EvidenceId] = []
    state_changes: list[StateChange] = []
    observed_cost: Cost
    uncertainty: str | None = None
    detail: str | None = None

    @model_validator(mode="after")
    def _check(self) -> ActResult:
        if self.act == ActType.defer and self.status not in (ActStatus.deferred, ActStatus.failed):
            raise ValueError("defer is a scheduling decision: status must be deferred or failed")
        if self.status == ActStatus.deferred and self.act != ActType.defer:
            raise ValueError("only defer may report status deferred")
        if self.status == ActStatus.succeeded and self.receipt is None:
            raise ValueError("succeeded requires a receipt")
        if self.status in (ActStatus.failed, ActStatus.skipped, ActStatus.waiting) and not self.detail:
            raise ValueError(f"{self.status} requires a detail explaining why")
        return self


class FailureCategory(StrEnum):
    missing_receipt = "missing_receipt"
    nonzero_exit = "nonzero_exit"
    check_failed = "check_failed"
    budget_exceeded = "budget_exceeded"
    unsupported_claim = "unsupported_claim"
    invalid_provenance = "invalid_provenance"
    timeout = "timeout"
    cancelled = "cancelled"
    other = "other"


class CriterionCheck(Contract):
    criterion: NonEmpty
    passed: bool
    evidence_ids: list[EvidenceId] = []


class CriticReport(Contract):
    contract_version: Literal[1] = 1
    id: UUID
    act_result_id: UUID
    passed: bool
    checked_criteria: list[CriterionCheck] = Field(min_length=1)
    supporting_evidence_ids: list[EvidenceId] = []
    contradicting_evidence_ids: list[EvidenceId] = []
    failure_category: FailureCategory | None = None
    confidence_change: Signed
    recommended_next: NonEmpty

    @model_validator(mode="after")
    def _check(self) -> CriticReport:
        all_ok = all(c.passed for c in self.checked_criteria)
        if self.passed and (not all_ok or self.failure_category is not None):
            raise ValueError("passed requires every criterion passed and no failure_category")
        if not self.passed and self.failure_category is None:
            raise ValueError("a failed report needs a failure_category")
        return self


class ValidationStatus(StrEnum):
    unvalidated = "unvalidated"
    supported = "supported"
    refuted = "refuted"
    insufficient_evidence = "insufficient_evidence"


class Reflection(Contract):
    contract_version: Literal[1] = 1
    id: UUID
    evidence_ids: list[EvidenceId] = Field(min_length=1)
    conclusion: NonEmpty
    is_hypothesis: bool
    supported_changes: list[str] = []
    remaining_questions: list[str] = []
    next_task_refs: list[str] = []
    validation_status: ValidationStatus
    created_at: UtcDatetime


# --- Task / run states (SQLite ledger) ----------------------------------------------------

class TaskState(StrEnum):
    queued = "queued"
    leased = "leased"
    running = "running"
    waiting = "waiting"  # e.g. no reasoner configured
    waiting_for_approval = "waiting_for_approval"
    waiting_for_input = "waiting_for_input"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"
    interrupted = "interrupted"


class PublicationState(StrEnum):
    """Execution finished is distinct from memory publication (SPEC 4)."""
    not_applicable = "not_applicable"
    pending = "pending"
    published = "published"
    failed = "failed"


class RunState(StrEnum):
    starting = "starting"
    running = "running"
    waiting_for_approval = "waiting_for_approval"
    waiting_for_input = "waiting_for_input"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"
    interrupted = "interrupted"


class RequestKind(StrEnum):
    approval = "approval"
    input = "input"


class RequestStatus(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    expired = "expired"  # treated as reject


class PendingRequest(Contract):
    contract_version: Literal[1] = 1
    id: UUID
    kind: RequestKind
    action: NonEmpty
    target: NonEmpty
    requesting_run_id: NonEmpty
    created_at: UtcDatetime
    expires_at: UtcDatetime
    status: RequestStatus
    resolved_by: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _check(self) -> PendingRequest:
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must follow created_at")
        return self


# --- Normalized provider events -----------------------------------------------------------

class Provider(StrEnum):
    claude = "claude"
    codex = "codex"
    local = "local"


class ProviderEventType(StrEnum):
    run_started = "run_started"
    text_delta = "text_delta"
    tool_started = "tool_started"
    tool_result = "tool_result"
    approval_required = "approval_required"
    input_required = "input_required"
    usage = "usage"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"
    interrupted = "interrupted"


class Usage(Contract):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    usd: float | None = Field(default=None, ge=0)


_REQUIRED = {
    ProviderEventType.run_started: ("session_id",),
    ProviderEventType.text_delta: ("text",),
    ProviderEventType.tool_started: ("tool_name", "tool_call_id"),
    ProviderEventType.tool_result: ("tool_call_id",),
    ProviderEventType.approval_required: ("request",),
    ProviderEventType.input_required: ("request",),
    ProviderEventType.usage: ("usage",),
    ProviderEventType.failed: ("error",),
    ProviderEventType.interrupted: ("error",),
}


class ProviderEvent(Contract):
    contract_version: Literal[1] = 1
    type: ProviderEventType
    provider: Provider
    run_id: NonEmpty
    seq: int = Field(ge=0)
    at: UtcDatetime
    session_id: str | None = None
    text: str | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    usage: Usage | None = None
    request: PendingRequest | None = None
    error: str | None = None
    provider_meta: dict[str, Any] = {}

    @model_validator(mode="after")
    def _check(self) -> ProviderEvent:
        missing = [f for f in _REQUIRED.get(self.type, ()) if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.type} requires {missing}")
        return self
