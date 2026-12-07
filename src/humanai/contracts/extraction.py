"""WP-20 reviewable extraction: what a reasoner may propose from a note, and the stored, reviewable candidate."""
from __future__ import annotations

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field

from .core import AssertionKey, Attribution, Contract, NonEmpty


class CandidateKind(StrEnum):
    """First release: no action, instruction or tool-outcome kinds exist, so none can be proposed."""
    fact = "fact"  # something the author states as true (about themself or a project)
    preference = "preference"  # the author's own preference
    reported = "reported"  # what someone else said, attributed to that speaker
    commitment = "commitment"  # a prospective action; review-only (activation is the explicit commitment workflow)


class ProposedCandidate(Contract):
    kind: CandidateKind
    statement: NonEmpty  # concise; keeps negation, conditions and who said what
    attribution: Attribution
    quote: NonEmpty  # the exact supporting words from the note
    uncertainty: str | None = None
    assertion: AssertionKey | None = None  # v2 (WP-23): direct facts/preferences only; checked locally before use


class ExtractionOutput(Contract):
    """The reasoner's whole reply. An empty list is a valid, completed preview (the model may abstain)."""
    contract_version: Literal[2] = 2
    candidates: list[ProposedCandidate] = []


class CandidateDisposition(StrEnum):
    pending = "pending"  # eligible for individual approval
    review_only = "review_only"  # shown with its reason; cannot be approved through the first-release path
    accepted = "accepted"
    rejected = "rejected"


class ExtractionCandidate(Contract):
    """A validated candidate as stored for review; `span` indexes the stored note text. v2 (WP-23) adds the locally
    validated `assertion` (or `key_reason`, why a proposed key was dropped); a stored v1 candidate is keyless."""
    contract_version: Literal[2] = 2
    id: UUID
    event_id: UUID
    n: int = Field(ge=1)
    kind: CandidateKind
    statement: NonEmpty
    attribution: Attribution
    quote: NonEmpty
    span: tuple[int, int]
    uncertainty: str | None = None
    disposition: CandidateDisposition
    review_reason: str | None = None
    memory_id: UUID | None = None
    assertion: AssertionKey | None = None
    key_reason: str | None = None


__all__ = ["CandidateDisposition", "CandidateKind", "ExtractionCandidate", "ExtractionOutput", "ProposedCandidate"]
