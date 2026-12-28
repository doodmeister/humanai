"""Shared types, MemoryRecord (SPEC 4), Goal (SPEC 7.6), client profile and error envelope (SPEC 9).

Every top-level contract has a `contract_version` Literal. Changing a contract means bumping
that Literal, regenerating `docs/contracts.md` and listing affected packets in HANDOFF.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator


def _to_utc(v: datetime) -> datetime:
    return v.astimezone(timezone.utc)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]
"""Timezone-aware input only (naive datetimes are rejected); normalized to UTC."""
Unit = Annotated[float, Field(ge=0.0, le=1.0)]
Signed = Annotated[float, Field(ge=-1.0, le=1.0)]
NonEmpty = Annotated[str, Field(min_length=1)]
MAX_QUESTIONS = 3
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
"""A question a memory answers (WP-36): a search aid in other words than the content, never a claim."""
EvidenceId = NonEmpty  # memory UUID, source event ID, receipt ID or artifact ref, as text


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scope(StrEnum):
    user = "user"
    project = "project"
    session = "session"


class MemoryKind(StrEnum):
    working = "working"
    episodic = "episodic"
    semantic = "semantic"
    procedural = "procedural"
    prospective = "prospective"
    relationship = "relationship"
    autobiographical = "autobiographical"
    self_model = "self_model"


class EpistemicStatus(StrEnum):
    observed = "observed"
    user_asserted = "user_asserted"
    tool_verified = "tool_verified"
    inferred = "inferred"
    hypothetical = "hypothetical"
    generated_summary = "generated_summary"


class Lifecycle(StrEnum):
    candidate = "candidate"
    active = "active"
    disputed = "disputed"
    superseded = "superseded"
    archived = "archived"
    deleted = "deleted"


class IndexingStatus(StrEnum):
    pending = "pending"
    indexed = "indexed"
    failed = "failed"
    purged = "purged"


class SourceActor(StrEnum):
    user = "user"
    assistant = "assistant"
    tool = "tool"
    provider = "provider"
    system = "system"
    import_ = "import"


class Sensitivity(StrEnum):
    normal = "normal"
    personal = "personal"
    sensitive = "sensitive"


# --- MemoryRecord -------------------------------------------------------------------------

class Provenance(Contract):
    source_actor: SourceActor
    source_type: NonEmpty
    source_event_ids: list[UUID] = []
    source_memory_ids: list[UUID] = []
    source_artifact_refs: list[str] = []
    evidence_excerpt: str | None = None
    content_hash: str | None = None


class Affect(Contract):
    valence: Signed
    intensity: Unit
    label: str | None = None


class Access(Contract):
    last_access: UtcDatetime | None = None
    access_count: int = Field(ge=0)


class RevisionKind(StrEnum):
    correction = "correction"  # the earlier value was wrong
    change_over_time = "change_over_time"  # the earlier value was true until valid_to


class Revision(Contract):
    supersedes: list[UUID] = []
    superseded_by: UUID | None = None
    kind: RevisionKind | None = None  # why this record was superseded / supersedes
    contradicts: list[UUID] = []


class AttributionMode(StrEnum):
    direct = "direct"  # the source asserts it as true
    quoted = "quoted"  # the source repeats someone's words
    reported = "reported"  # the source reports what someone else believes/said, paraphrased
    hypothetical = "hypothetical"  # "what if", plans, simulations, dream output
    fictional = "fictional"  # stories, examples, role-play


class Attribution(Contract):
    """Who holds the content and how: never lost between capture and recall (SPEC 5)."""
    mode: AttributionMode
    speaker: str | None = None  # who said it, for quoted/reported
    about: NonEmpty = "user"  # whose fact it is: "user", "assistant", or another entity


class AssertionKey(Contract):
    """Structured key for belief revision: same subject+predicate+qualifier compete; others coexist."""
    subject: NonEmpty
    predicate: NonEmpty
    value: NonEmpty
    negated: bool = False
    qualifier: str | None = None  # narrower situation, e.g. "tutorials"; a qualified value overrides, not erases


def norm_name(name: str) -> str:
    """The one normal form assertion subjects and predicates are compared by (WP-24, decisions.md #64 1A): trimmed,
    case-folded, runs of spaces and hyphens as `_`. `Person:Sam` and `person:sam` are one subject; nothing else is
    matched without an operator merge."""
    return re.sub(r"[\s\-]+", "_", name.strip().casefold())


class Indexing(Contract):
    embedding_model: str | None = None
    embedding_revision: str | None = None
    content_version: int = Field(ge=1)
    status: IndexingStatus


class Retention(Contract):
    sensitivity: Sensitivity
    policy: str | None = None
    protected: bool
    expires_at: UtcDatetime | None = None


class MemoryRecord(Contract):
    contract_version: Literal[2, 3] = 3  # v2 (before `questions`) stays readable: stored records are never rewritten
    id: UUID
    schema_version: Literal[1] = 1
    record_version: int = Field(ge=1)
    namespace: NonEmpty
    scope: Scope
    kind: MemoryKind
    content: str
    summary: str | None = None
    questions: list[Question] = Field(default=[], max_length=MAX_QUESTIONS)
    entity_refs: list[str] = []
    tags: list[str] = []
    event_time: UtcDatetime
    recorded_time: UtcDatetime
    valid_from: UtcDatetime | None = None
    valid_to: UtcDatetime | None = None
    provenance: Provenance
    epistemic_status: EpistemicStatus
    confidence: Unit  # belief strength, kept separate from epistemic status (truth)
    importance: Unit
    salience: Unit
    affect: Affect | None = None
    access: Access
    lifecycle: Lifecycle
    revision: Revision
    indexing: Indexing
    retention: Retention
    attribution: Attribution
    assertion: AssertionKey | None = None

    @model_validator(mode="after")
    def _check(self) -> MemoryRecord:
        if (self.attribution.mode in (AttributionMode.hypothetical, AttributionMode.fictional)
                and self.epistemic_status != EpistemicStatus.hypothetical):
            raise ValueError(f"{self.attribution.mode} content must have epistemic_status hypothetical")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("valid_to precedes valid_from")
        if self.id in self.revision.supersedes or self.id in self.revision.contradicts:
            raise ValueError("record cannot supersede or contradict itself")
        if self.lifecycle == Lifecycle.superseded and self.revision.superseded_by is None:
            raise ValueError("superseded record needs superseded_by")
        return self


# --- Goal (SPEC 7.6) ----------------------------------------------------------------------

class GoalStatus(StrEnum):
    proposed = "proposed"
    active = "active"
    blocked = "blocked"
    paused = "paused"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"


class Authorization(StrEnum):
    """User approval is distinct from goal existence."""
    not_required = "not_required"
    pending = "pending"
    granted = "granted"
    denied = "denied"


class GoalStep(Contract):
    """The runnable step of a goal (SPEC 7.6), executed by the local tool executor (SPEC 7.5): argument array,
    working directory and grant (narrowed by the user's `[tools]` policy), bounded execution policy,
    preconditions and completion checks. A goal with children and a step runs its step last, as its check."""
    argv: list[NonEmpty] = Field(min_length=1)
    cwd: NonEmpty
    roots: list[NonEmpty] = Field(min_length=1)  # granted roots for this step (subset of the user's policy)
    allowlist: list[NonEmpty] = Field(min_length=1)  # granted executables
    timeout_seconds: float | None = Field(default=None, gt=0)
    idempotent: bool = False  # False: never re-run blindly after an uncertain or completed run
    requires: list[NonEmpty] = []  # precondition: paths (relative to cwd) that must exist before it runs
    expected_output: NonEmpty
    check: list[NonEmpty] = []  # completion check command (argv); must exit 0 after the step
    produces: list[NonEmpty] = []  # paths (relative to cwd) it writes; must exist after; overlapping writes serialize


class Goal(Contract):
    contract_version: Literal[2] = 2
    id: UUID
    version: int = Field(ge=1)
    description: NonEmpty
    owner: NonEmpty
    namespace: NonEmpty
    scope: Scope
    source_refs: list[str] = []
    authorization: Authorization
    authorization_refs: list[str] = []
    priority: Unit
    due_at: UtcDatetime | None = None
    parent_id: UUID | None = None
    child_ids: list[UUID] = []
    depends_on: list[UUID] = []
    success_criteria: list[NonEmpty] = Field(min_length=1)
    status: GoalStatus
    plan_ids: list[UUID] = []
    run_ids: list[str] = []
    outcome_ids: list[UUID] = []
    step: GoalStep | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def _check(self) -> Goal:
        if self.id in self.child_ids or self.id in self.depends_on or self.parent_id == self.id:
            raise ValueError("goal cannot reference itself")
        if self.parent_id is not None and self.parent_id in self.child_ids:
            raise ValueError("parent cannot also be a child")
        return self


# --- Client profile and error envelope (SPEC 9) -------------------------------------------

class ClientKind(StrEnum):
    claude_code = "claude_code"
    codex = "codex"
    cli = "cli"
    ui = "ui"


class ClientProfile(Contract):
    """The bearer token is never part of the profile."""
    contract_version: Literal[1] = 1
    profile_id: UUID
    client_kind: ClientKind
    namespace: NonEmpty
    allowed_scopes: list[Scope] = Field(min_length=1)
    roles: list[NonEmpty] = []
    created_at: UtcDatetime
    revoked_at: UtcDatetime | None = None


class ErrorCode(StrEnum):
    unauthenticated = "unauthenticated"
    scope_denied = "scope_denied"
    not_found = "not_found"
    invalid_argument = "invalid_argument"
    version_conflict = "version_conflict"
    unavailable = "unavailable"
    degraded = "degraded"
    budget_exceeded = "budget_exceeded"
    disabled = "disabled"


class ErrorBody(Contract):
    code: ErrorCode
    message: str
    retryable: bool
    details: dict[str, Any] = {}

    @model_validator(mode="after")
    def _check(self) -> ErrorBody:
        if self.code == ErrorCode.version_conflict and not isinstance(self.details.get("current_version"), int):
            raise ValueError("version_conflict must return details.current_version (int)")
        if self.code == ErrorCode.degraded and not self.details.get("missing_capability"):
            raise ValueError("degraded must name details.missing_capability")
        return self


class ErrorEnvelope(Contract):
    contract_version: Literal[1] = 1
    error: ErrorBody
