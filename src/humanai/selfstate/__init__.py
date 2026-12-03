"""Working self, identity, drives, appraisal and attention (SPEC 7.1, 7.2).

Small frozen state components and pure update functions that take an explicit time (controlled clock).
`SelfState` is the single owner inside the daemon: it persists the state with timestamps, and its
`request_focus` is the only door that changes the focus target or the working set (SPEC 3.2); a test
fails if any other module does. Nothing here calls a model, and nothing here writes canonical memory:
mood is an operational summary of evidence, never evidence about the world.
"""
from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field

from humanai.contracts import ActType

if TYPE_CHECKING:
    from humanai.contracts import ContextGetOut
    from humanai.settings import Layout, SelfStateS, Settings

SCHEMA_VERSION = 1
U = Annotated[float, Field(ge=0.0, le=1.0)]


class _M(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Appraisal(_M):
    """Felt-sense vector: [0,1] uncertainty/novelty/tension/load, [-1,1] valence; neutral is 0."""
    uncertainty: U = 0.0
    novelty: U = 0.0
    tension: U = 0.0
    load: U = 0.0  # measured: context saturation, queue pressure, recent error rate
    valence: float = Field(default=0.0, ge=-1.0, le=1.0)


class Drives(_M):
    """Drive pressures in [0,1]; they produce candidate priorities, never mandatory actions."""
    understanding: U = 0.0
    competence: U = 0.0
    connection: U = 0.0
    autonomy: U = 0.0
    coherence: U = 0.0


FIELDS = {**{f: "appraisal" for f in Appraisal.model_fields}, **{f: "drives" for f in Drives.model_fields}}


class IdentityVersion(_M):
    version: int = Field(ge=1)
    at: datetime
    display_name: str = Field(min_length=1)
    values: tuple[str, ...]
    traits: dict[str, float]
    reason: str


class Identity(_M):
    """One application identity: stable UUID, provider-independent, versioned values/traits (history kept)."""
    id: uuid.UUID
    created_at: datetime
    versions: tuple[IdentityVersion, ...] = Field(min_length=1)

    @property
    def current(self) -> IdentityVersion:
        return self.versions[-1]


class Attention(_M):
    namespace: str | None = None
    focus_target: str | None = None
    working_set: tuple[str, ...] = ()
    deferred: tuple[tuple[str, str], ...] = ()  # (candidate id, reason)
    reason: str = ""
    evidence_id: str | None = None
    changed_at: datetime | None = None


class Change(_M):
    at: datetime
    target: str
    change: str
    evidence_id: str | None


class WorkingSelf(_M):
    schema_version: int = SCHEMA_VERSION
    identity: Identity
    appraisal: Appraisal = Appraisal()
    drives: Drives = Drives()
    attention: Attention = Attention()
    failures: dict[str, int] = {}  # error type -> consecutive failures
    open_questions: tuple[str, ...] = ()
    limits: tuple[str, ...] = ()  # evidence-based capability limits, set by observed outcomes
    updated_at: datetime
    trace: tuple[Change, ...] = ()


class SignalKind(StrEnum):
    question = "question"  # unresolved question / ambiguous reference (key = the question)
    conflict = "conflict"
    missing_evidence = "missing_evidence"
    success = "success"  # verified (key = error type it clears)
    failure = "failure"  # verified (key = error type)
    user_request = "user_request"
    preference = "preference"
    commitment_pending = "commitment_pending"
    authorized_step = "authorized_step"
    goal_progress = "goal_progress"
    novelty = "novelty"
    load = "load"  # magnitude = measured load; sets rather than adds
    resolved = "resolved"  # key = the question answered


class Signal(_M):
    kind: SignalKind
    evidence_id: str = Field(min_length=1)  # every important update names its trigger
    at: datetime
    magnitude: float = Field(default=1.0, ge=0.0, le=1.0)
    key: str | None = None


def check_policy(p: SelfStateS) -> None:
    for kind, deltas in p.events.items():
        SignalKind(kind)
        if bad := set(deltas) - set(FIELDS):
            raise ValueError(f"[selfstate.events] {kind}: unknown fields {sorted(bad)}")
    if bad := set(p.score) ^ {"benefit", "cost", "alignment", "urgency", "drive"}:
        raise ValueError(f"[selfstate.score] keys mismatch: {sorted(bad)}")
    if bad := set(p.salience) ^ {"relevance", "due_commitment", "active_goal", "conflict", "novelty"}:
        raise ValueError(f"[selfstate.salience] keys mismatch: {sorted(bad)}")
    untiered_max = sum(v for k, v in p.score.items() if k != "cost")  # every term is bounded by its weight
    if p.priority_tier_bonus <= untiered_max:
        raise ValueError(f"priority_tier_bonus {p.priority_tier_bonus} must exceed {untiered_max} so the active "
                         "request and due commitments never lose to an untiered candidate (SPEC 7.2)")


# ---------------- pure updates ----------------

def decay(x: float, elapsed_seconds: float, half_life_seconds: float) -> float:
    """Elapsed-time-aware decay toward neutral (0)."""
    return x * 0.5 ** (max(0.0, elapsed_seconds) / half_life_seconds)


def settle(ws: WorkingSelf, now: datetime, p: SelfStateS) -> WorkingSelf:
    """The state as of `now`: transient values decayed by the time since `updated_at` (never negative time)."""
    dt = (now - ws.updated_at).total_seconds()
    if dt <= 0:
        return ws
    hl = p.half_life_minutes * 60
    return ws.model_copy(update={
        "appraisal": Appraisal(**{k: decay(v, dt, hl) for k, v in ws.appraisal.model_dump().items()}),
        "drives": Drives(**{k: decay(v, dt, hl) for k, v in ws.drives.model_dump().items()}),
        "updated_at": now})


def _clamp(field: str, v: float) -> float:
    return max(-1.0 if field == "valence" else 0.0, min(1.0, v))


def _trace(ws: WorkingSelf, p: SelfStateS, *changes: Change) -> tuple[Change, ...]:
    return (ws.trace + changes)[-p.trace_max:]


def apply(ws: WorkingSelf, sig: Signal, p: SelfStateS) -> WorkingSelf:
    """One evidence-triggered update: settle to the signal's time, add configured weights, clamp, trace it."""
    ws = settle(ws, sig.at, p)
    parts = {"appraisal": ws.appraisal.model_dump(), "drives": ws.drives.model_dump()}
    if sig.kind == SignalKind.load:
        deltas = {"load": sig.magnitude - parts["appraisal"]["load"]}
    else:
        deltas = {f: w * sig.magnitude for f, w in p.events.get(sig.kind, {}).items()}
    said = []
    for f, dv in deltas.items():
        part = parts[FIELDS[f]]
        new = _clamp(f, part[f] + dv)
        if round(new, 4) != round(part[f], 4):
            said.append(f"{f} {part[f]:.2f}->{new:.2f}")
        part[f] = new
    failures, questions = dict(ws.failures), list(ws.open_questions)
    if sig.key and sig.kind == SignalKind.failure:
        failures[sig.key] = failures.get(sig.key, 0) + 1
        said.append(f"failures[{sig.key}]={failures[sig.key]}")
    elif sig.key and sig.kind == SignalKind.success and sig.key in failures:
        del failures[sig.key]
        said.append(f"failures[{sig.key}] cleared")
    elif sig.key and sig.kind == SignalKind.question and sig.key not in questions:
        questions.append(sig.key)
        said.append("open question added")
    elif sig.key and sig.kind == SignalKind.resolved and sig.key in questions:
        questions.remove(sig.key)
        said.append("open question resolved")
    change = Change(at=sig.at, target=f"state:{sig.kind}", change=", ".join(said) or "no change", evidence_id=sig.evidence_id)
    return ws.model_copy(update={"appraisal": Appraisal(**parts["appraisal"]), "drives": Drives(**parts["drives"]),
                                 "failures": failures, "open_questions": tuple(questions),
                                 "trace": _trace(ws, p, change)})


def measure_load(context_used: int, context_budget: int, queue_depth: int, queue_capacity: int,
                 recent_errors: int, recent_total: int) -> float:
    """Load from measurements (no simulated exhaustion): the worst of saturation, queue pressure, error rate."""
    ratios = [context_used / context_budget if context_budget else 0.0,
              queue_depth / queue_capacity if queue_capacity else 0.0,
              recent_errors / recent_total if recent_total else 0.0]
    return max(0.0, min(1.0, max(ratios)))


# ---------------- decisions ----------------

class Decision(_M):
    act: ActType
    reason: str
    contributions: dict[str, float]


def next_act(ws: WorkingSelf, p: SelfStateS, *, retrieved: bool, error_type: str | None = None,
             background: bool = False, on: bool = True) -> Decision:
    """Deterministic act choice for a turn/task. `on=False` is the ablation: state is ignored."""
    a = ws.appraisal
    seen = {"uncertainty": round(a.uncertainty, 4), "load": round(a.load, 4),
            "failures": float(ws.failures.get(error_type, 0)) if error_type else 0.0}
    if not on:
        return Decision(act=ActType.respond, reason="working-self components disabled (ablation)", contributions={})
    if background and a.load >= p.defer_background_load:
        return Decision(act=ActType.defer, reason=f"load {a.load:.2f} >= {p.defer_background_load}: deep background "
                        "work deferred", contributions=seen)
    if error_type and ws.failures.get(error_type, 0) >= p.repeat_failure_count:
        return Decision(act=ActType.plan_goal, reason=f"{ws.failures[error_type]} failures of {error_type!r}: retrieve "
                        "prior fixes and revise the plan instead of retrying the failing method", contributions=seen)
    if a.uncertainty >= p.clarify_uncertainty:
        if not retrieved:
            return Decision(act=ActType.retrieve_context, reason=f"uncertainty {a.uncertainty:.2f}: retrieve evidence "
                            "first", contributions=seen)
        return Decision(act=ActType.clarify, reason=f"uncertainty {a.uncertainty:.2f} after retrieval: ask a targeted "
                        "clarifying question", contributions=seen)
    return Decision(act=ActType.respond, reason="no state condition requires another act", contributions=seen)


class Candidate(_M):
    id: str
    description: str
    expected_benefit: U = 0.0
    cost: U = 0.0
    goal_alignment: U = 0.0
    urgency: U = 0.0
    relevance: float = Field(default=1.0, ge=0.0, le=1.0)
    drive: str | None = None  # the drive this candidate serves
    active_request: bool = False
    due_commitment: bool = False
    authorized: bool = True
    within_budget: bool = True
    evidence_ok: bool = True
    dependencies_ready: bool = True
    interrupts_user: bool = False
    starts_project: bool = False


class Scored(_M):
    candidate_id: str
    eligible: bool
    gate: str | None
    total: float
    contributions: dict[str, float]
    policy_version: int


def score(c: Candidate, ws: WorkingSelf, p: SelfStateS, drives_on: bool = True) -> Scored:
    """Gate first (scope/authorization, budget, evidence, dependencies, relevance), then the SPEC 7.2 sum."""
    gate = next((why for bad, why in (
        (not c.authorized, "not authorized / out of scope"), (not c.within_budget, "over budget"),
        (not c.evidence_ok, "insufficient evidence"), (not c.dependencies_ready, "dependencies not ready"),
        ((c.interrupts_user or c.starts_project) and c.relevance < p.min_relevance_to_interrupt,
         "novelty without relevance cannot interrupt the user or start a project")) if bad), None)
    w = p.score
    pressure = getattr(ws.drives, c.drive) if c.drive and drives_on else 0.0
    parts = {"benefit": w["benefit"] * c.expected_benefit, "cost": -w["cost"] * c.cost,
             "alignment": w["alignment"] * c.goal_alignment, "urgency": w["urgency"] * c.urgency,
             "drive": w["drive"] * pressure,
             "priority_tier": p.priority_tier_bonus if (c.active_request or c.due_commitment) else 0.0}
    return Scored(candidate_id=c.id, eligible=gate is None, gate=gate, total=round(sum(parts.values()), 6),
                  contributions={k: round(v, 6) for k, v in parts.items()}, policy_version=p.policy_version)


def rank(cands: Iterable[Candidate], ws: WorkingSelf, p: SelfStateS, drives_on: bool = True) -> list[Scored]:
    """Eligible candidates by total (ties keep input order), then gated ones."""
    out = [score(c, ws, p, drives_on) for c in cands]
    return sorted(out, key=lambda s: (not s.eligible, -s.total))


# ---------------- attention ----------------

class Item(_M):
    id: str
    tokens: int = Field(ge=0)
    relevance: float = Field(ge=0.0, le=1.0)
    active_request: bool = False
    due_commitment: bool = False
    active_goal: bool = False
    conflict: bool = False
    novelty: U = 0.0
    valid: bool = True


class Choice(_M):
    focus_target: str | None
    selected: tuple[str, ...]
    deferred: tuple[tuple[str, str], ...]
    budget: int
    salience: dict[str, float]


def attend(items: list[Item], ws: WorkingSelf, budget: int, p: SelfStateS, on: bool = True) -> Choice:
    """Bounded working set by token budget and relevance (no fixed item count).

    `on=False` is the ablation: candidates are taken in the given order until the budget is spent.
    Under load the budget tightens; the active request is always kept.
    """
    if not on:
        sel, used, dfr = [], 0, []
        for it in items:
            if used + it.tokens <= budget:
                sel.append(it.id)
                used += it.tokens
            else:
                dfr.append((it.id, "over budget"))
        return Choice(focus_target=sel[0] if sel else None, selected=tuple(sel), deferred=tuple(dfr), budget=budget,
                      salience={})
    w = p.salience
    sal = {it.id: round(w["relevance"] * it.relevance + w["due_commitment"] * it.due_commitment
                        + w["active_goal"] * it.active_goal + w["conflict"] * it.conflict
                        + w["novelty"] * it.novelty * it.relevance, 6) for it in items}
    eff = int(budget * (1 - p.load_tighten * ws.appraisal.load))
    sel, used, dfr = [], 0, []
    for it in sorted(items, key=lambda i: (not i.active_request, -sal[i.id])):
        if not it.valid:
            dfr.append((it.id, "invalid or stale memory"))
        elif it.active_request:
            sel.append(it.id)
            used += it.tokens
        elif sal[it.id] < p.min_salience:
            dfr.append((it.id, f"low salience {sal[it.id]:.2f} < {p.min_salience}"))
        elif used + it.tokens > eff:
            dfr.append((it.id, f"over budget ({eff} tokens at load {ws.appraisal.load:.2f})"))
        else:
            sel.append(it.id)
            used += it.tokens
    return Choice(focus_target=sel[0] if sel else None, selected=tuple(sel), deferred=tuple(dfr), budget=eff,
                  salience=sal)


# ---------------- identity ----------------

def new_identity(cfg, now: datetime) -> Identity:
    return Identity(id=uuid.uuid4(), created_at=now, versions=(IdentityVersion(
        version=1, at=now, display_name=cfg.display_name, values=tuple(cfg.values), traits=dict(cfg.traits),
        reason="initial engineering defaults (SPEC 7.1)"),))


def sync_identity(ident: Identity, cfg, now: datetime) -> Identity:
    """Explicit user configuration appends a version; history is kept, never rewritten."""
    cur = ident.current
    if (cur.display_name, cur.values, cur.traits) == (cfg.display_name, tuple(cfg.values), dict(cfg.traits)):
        return ident
    v = IdentityVersion(version=cur.version + 1, at=now, display_name=cfg.display_name, values=tuple(cfg.values),
                        traits=dict(cfg.traits), reason="user configuration ([selfstate.identity])")
    return ident.model_copy(update={"versions": ident.versions + (v,)})


# ---------------- projection ----------------

def _short(text: str, n: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def projection(ws: WorkingSelf, namespaces: Collection[str], pkt: ContextGetOut | None = None) -> str:
    """Short working-self summary for the context packet; focus only when its namespace is visible."""
    ident = ws.identity.current
    out = [f"{ident.display_name} (assistant identity {ws.identity.id}, v{ident.version})"]
    at = ws.attention
    if at.focus_target and at.namespace in namespaces:
        out.append(f"focus: {_short(at.focus_target)}")
    if pkt is not None:
        if due := [i for i in pkt.items if i.reason == "commitment due"]:
            out.append(f"commitment due: {_short(due[0].content)}")
        if pkt.goals:
            out.append(f"goal: {_short(pkt.goals[0].description)}")
        if norms := [i for i in pkt.items if i.kind == "relationship"][:2]:
            out.append("norms: " + "; ".join(_short(i.content, 60) for i in norms))
    a = ws.appraisal
    out.append(f"uncertainty {a.uncertainty:.2f}, tension {a.tension:.2f}, load {a.load:.2f}")
    if ws.open_questions:
        out.append(f"{len(ws.open_questions)} open question(s): {_short(ws.open_questions[-1], 60)}")
    if ws.limits:
        out.append("limits: " + "; ".join(_short(x, 60) for x in ws.limits[:3]))
    return " | ".join(out)


# ---------------- the owner and focus door ----------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SelfState:
    """Single owner of the persisted working self (the daemon is the only writer process)."""

    def __init__(self, s: Settings, layout: Layout, clock: Callable[[], datetime] = _utcnow):
        check_policy(s.selfstate)
        self.p, self.path, self.clock = s.selfstate, layout.selfstate_file, clock
        self._lock = threading.Lock()
        now = clock()
        if self.path.exists():
            ws = WorkingSelf.model_validate_json(self.path.read_text(encoding="utf-8"))
        else:
            ws = WorkingSelf(identity=new_identity(self.p.identity, now), updated_at=now)
        ident = sync_identity(ws.identity, self.p.identity, now)
        if ident is not ws.identity:
            ws = ws.model_copy(update={"identity": ident, "trace": _trace(ws, self.p, Change(
                at=now, target="identity", change=f"v{ident.current.version}: {ident.current.reason}",
                evidence_id=None))})
        self._ws = ws
        self._save()

    @property
    def state(self) -> WorkingSelf:
        """The state as of now (decayed by the elapsed time since it was last updated)."""
        return settle(self._ws, self.clock(), self.p)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(self._ws.model_dump_json(indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def observe(self, sig: Signal) -> WorkingSelf:
        with self._lock:
            self._ws = apply(self._ws, sig, self.p)
            self._save()
            return self._ws

    def set_limits(self, limits: tuple[str, ...], evidence_id: str) -> WorkingSelf:
        """Evidence-based capability limits (WP-15 capability estimates); traced with the evidence that changed them."""
        with self._lock:
            now = self.clock()
            ws = settle(self._ws, now, self.p)
            change = Change(at=now, target="limits", change=f"{len(ws.limits)} -> {len(limits)} limit(s)",
                            evidence_id=evidence_id)
            self._ws = ws.model_copy(update={"limits": tuple(limits), "trace": _trace(ws, self.p, change)})
            self._save()
            return self._ws

    def request_focus(self, namespace: str, choice: Choice, reason: str, evidence_id: str | None) -> Attention:
        """THE focus-change door (SPEC 3.2): the only place focus or the working set changes."""
        with self._lock:
            now = self.clock()
            ws = settle(self._ws, now, self.p)
            att = Attention(namespace=namespace, focus_target=choice.focus_target, working_set=choice.selected,
                            deferred=choice.deferred, reason=reason, evidence_id=evidence_id, changed_at=now)
            change = Change(at=now, target="attention", evidence_id=evidence_id,
                            change=f"focus {ws.attention.focus_target!r}->{att.focus_target!r}; "
                                   f"{len(att.working_set)} selected, {len(att.deferred)} deferred: {reason}")
            self._ws = ws.model_copy(update={"attention": att, "trace": _trace(ws, self.p, change)})
            self._save()
            return att

    def projection(self, namespaces: Collection[str], pkt: ContextGetOut | None = None) -> str:
        return projection(self.state, namespaces, pkt)

    def summary(self) -> dict:
        ws = self.state
        return {"identity_id": str(ws.identity.id), "display_name": ws.identity.current.display_name,
                "identity_version": ws.identity.current.version, "updated_at": ws.updated_at.isoformat(),
                "appraisal": ws.appraisal.model_dump(), "drives": ws.drives.model_dump(),
                "focus": ws.attention.focus_target, "trace_len": len(ws.trace), "file": str(self.path)}
