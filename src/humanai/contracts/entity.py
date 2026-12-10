"""WP-24 entity matching (proposal docs/proposals/entity-matching.md, decisions.md #64): operator merges of two subject
names, kept as reversible aliases. Memories are never rewritten by a merge."""
from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import Field

from .core import Contract, NonEmpty, Scope, UtcDatetime


class EntityAlias(Contract):
    """`alias` names the same subject as `canonical` within one namespace and scope (both in `norm_name` form).
    One hop only: a canonical name is never itself an active alias. Unmerge revokes it as a new version."""
    contract_version: Literal[1] = 1
    id: UUID
    namespace: NonEmpty
    scope: Scope
    alias: NonEmpty
    canonical: NonEmpty
    version: int = Field(ge=1)
    lifecycle: Literal["active", "revoked"]
    reason: str | None = None
    created_at: UtcDatetime
    revoked_at: UtcDatetime | None = None


class MergeConflict(Contract):
    """Records under the two names that share a key (predicate + qualifier). For a merge, `memory_ids` are the ones
    the merge marks disputed (empty for a same-value pair, which is left as it is)."""
    predicate: NonEmpty
    qualifier: str | None = None
    values: list[str]
    memory_ids: list[UUID] = []
    question: str | None = None


class MergePreview(Contract):
    """What a merge or unmerge does (`applied` False: a dry run that wrote nothing) or did."""
    contract_version: Literal[1] = 1
    action: Literal["merge", "unmerge"]
    applied: bool
    replayed: bool = False
    alias: EntityAlias
    memories: dict[str, int] = {}  # merge: open direct assertions under each name of the two groups
    conflicts: list[MergeConflict] = []  # merge: competing values, disputed on apply
    same: list[MergeConflict] = []  # merge: the same value under both names, left as is
    restored: list[UUID] = []  # unmerge: records returned to their state before the alias
    changed_since: list[UUID] = []  # unmerge: records changed by something else since; listed for review, not touched
    notes: list[str] = []


__all__ = ["EntityAlias", "MergeConflict", "MergePreview"]
