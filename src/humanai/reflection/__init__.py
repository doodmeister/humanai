"""Reflection, initiative and dream (SPEC 7.5, 5, 8.1 examples 3 and 5).

The idle pass is a cheap in-process choice (no model): it picks at most one bounded unit and submits it as a
background task, so the scheduler's gates (one background task, one model-assisted cycle per interval,
autonomous model calls off until a provider is enabled), the per-cycle and daily budgets, foreground preemption,
the egress door and the ledger trace all apply. Units:

- issue: repeated failures of one task family -> retrieve the runs' receipts from the ledger, find what every
  failure shares, ask the reasoner for a scoped check grounded in those receipts -> a labeled hypothesis. Without
  a shared error (or a grounded answer) no cause is invented: the question is preserved.
- dream: new lived outcome episodes -> one hypothetical simulation ("what might explain/improve this") -> a
  hypothesis record linked to its evidence, never an observed fact or a lived episode.

A hypothesis becomes supported only through later tool-verified evidence that is not derived from it
(`can_support`); reflecting on it again is not validation.
"""
from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from pydantic import BaseModel, Field

from humanai.contracts import (ActStatus, Attribution, AttributionMode, Cost, EpistemicStatus, Lifecycle, MemoryKind,
                               MemoryRecord, ReceiptKind, Reflection, Scope, SourceActor, StateChange, StimulusKind,
                               ValidationStatus)
from humanai.learning import FAILURE, SUCCESS, Obs
from humanai.settings import Settings

HYPO_TAGS = {"dream", "reflection", "hypothesis", "consolidation", "pattern", "chapter", "question"}
LIVED = (EpistemicStatus.observed, EpistemicStatus.tool_verified, EpistemicStatus.user_asserted)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _h(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


# =============================== pure logic (unit-tested without stores) ===============================

@dataclass(frozen=True)
class Issue:
    namespace: str
    scope: str
    family: str
    failures: tuple[Obs, ...]  # since the family's last success here, oldest first

    @property
    def key(self) -> str:  # the issue stays the same while failures accumulate; a success ends it
        return _h(self.namespace, self.scope, self.family, self.failures[0].id)

    @property
    def tasks(self) -> set[str]:
        return {o.task_id for o in self.failures}


def find_issues(obs: Iterable[Obs], min_failures: int) -> list[Issue]:
    """Unresolved issues: failures of one (namespace, scope, family) after its last verified success, from at least
    `min_failures` independent tasks. Unavailable/cancelled/unverified runs say nothing about a cause."""
    groups: dict[tuple[str, str, str], list[Obs]] = {}
    for o in sorted(obs, key=lambda o: o.at):
        if o.outcome in (SUCCESS, FAILURE):
            groups.setdefault((o.namespace, o.scope, o.family), []).append(o)
    out = []
    for (ns, sc, fam), runs in groups.items():
        ok = [i for i, o in enumerate(runs) if o.outcome == SUCCESS]
        fails = tuple(runs[ok[-1] + 1:] if ok else runs)
        if len({o.task_id for o in fails}) >= min_failures:
            out.append(Issue(ns, sc, fam, fails))
    return sorted(out, key=lambda i: i.failures[0].at)


def common_condition(fails: Iterable[Obs]) -> dict[str, str]:
    """What every failure shares. Only a shared error signature is a supported common condition; a shared working
    directory or command is context. Empty dict: nothing shared."""
    fails = list(fails)
    out = {}
    for k, get in (("signature", lambda o: o.signature), ("cwd", lambda o: o.cwd), ("argv", lambda o: " ".join(o.argv))):
        vals = {get(o) for o in fails}
        if fails and len(vals) == 1 and next(iter(vals)):
            out[k] = next(iter(vals))
    return out


def supported(cond: dict[str, str]) -> bool:
    return "signature" in cond


@dataclass(frozen=True)
class Unit:
    kind: str  # issue | dream
    namespace: str
    scope: str
    dedup: str  # changes only with new evidence: the same evidence is never reflected on twice
    needs_model: bool
    description: str
    args: dict = field(default_factory=dict)


def choose(issues: list[Issue], published: dict[tuple[str, str], tuple[int, list[str]]], model_ok: bool,
           r, done=lambda dedup: False) -> tuple[Unit | None, str]:
    """At most one bounded unit: the oldest unresolved issue first, then a dream over new outcome episodes.
    A unit that needs a model is only chosen while autonomous model calls are allowed; `done(dedup)` = this
    evidence was already reflected on."""
    skipped = []
    for i in issues:
        need = supported(common_condition(i.failures))
        if done(f"reflect:{i.key}:{len(i.failures)}"):
            skipped.append(f"issue {i.family} already reflected on (no new failures)")
            continue
        if need and not model_ok:
            skipped.append(f"issue {i.family} needs a model (autonomous model calls disabled)")
            continue
        recent = i.failures[-r.max_evidence:]
        return Unit("issue", i.namespace, i.scope, f"reflect:{i.key}:{len(i.failures)}", need,
                    f"Reflect on {len(i.failures)} failures of {i.family} since its last success",
                    {"family": i.family, "runs": [{"task_id": o.task_id, "receipt_id": o.receipt_id, "cwd": o.cwd,
                                                   "argv": list(o.argv), "exit_status": o.exit_status,
                                                   "signature": o.signature} for o in recent]}), "issue"
    if model_ok:
        for (ns, sc), (n, ids) in sorted(published.items()):
            if n >= r.dream_min_evidence and not done(f"dream:{_h(ns, sc)}:{n // r.dream_min_evidence}"):
                return Unit("dream", ns, sc, f"dream:{_h(ns, sc)}:{n // r.dream_min_evidence}", True,
                            f"Dream over {len(ids)} recent outcome episodes", {"memory_ids": ids}), "dream"
    return None, "; ".join(skipped) or "nothing to reflect on (no unresolved issue, no new outcome episodes to dream on)"


class IssueOut(BaseModel):
    """Reasoner output for an issue (schema-validated, bounded repair)."""
    supported: bool = Field(description="true only if the cited runs support one common condition as the likely cause")
    condition: str = Field(description="the common condition the evidence supports")
    cited_receipts: list[str] = Field(description="receipt ids of the runs that support it")
    proposed_check: str = Field(description="one scoped check or fix that would confirm or remove the cause")
    next_step: str = Field(description="what should happen next, and who must authorize it")
    question: str = Field(default="", description="if not supported: the question that would resolve it")


class DreamOut(BaseModel):
    hypothesis: str = Field(description="one hypothesis that could explain or improve what was observed")
    cited_ids: list[str] = Field(description="ids of the observations it is about")
    test: str = Field(description="the controlled measurement that would support or refute it")


def grounded(cited: Iterable[str], allowed: Iterable[str], min_n: int) -> str | None:
    """None if the citations are a subset of the inputs with at least `min_n` of them; else the problem."""
    cited, allowed = list(dict.fromkeys(cited)), set(allowed)
    if unknown := [c for c in cited if c not in allowed]:
        return f"cites ids that were not in the evidence: {unknown}"
    if len(cited) < min_n:
        return f"cites {len(cited)} of the evidence ids, at least {min_n} needed"
    return None


def dream_input(rec: MemoryRecord) -> bool:
    """A dream draws only on lived evidence: never on hypotheses, summaries or reflections (no self-confirmation)."""
    return (rec.kind == MemoryKind.episodic and rec.epistemic_status in LIVED and rec.lifecycle == Lifecycle.active
            and rec.attribution.mode == AttributionMode.direct and not HYPO_TAGS & set(rec.tags))


def can_support(hyp: MemoryRecord, ev: MemoryRecord) -> tuple[bool, str]:
    """SPEC 5 / 8.1 ex. 5: only a real controlled check recorded after the hypothesis, not derived from it, can
    support it. Recalling or re-reflecting on the hypothesis is never validation."""
    if ev.epistemic_status != EpistemicStatus.tool_verified:
        return False, f"evidence {ev.id} is {ev.epistemic_status.value}, not a tool-verified measurement"
    if hyp.id in ev.provenance.source_memory_ids or HYPO_TAGS & set(ev.tags):
        return False, f"evidence {ev.id} is derived from a hypothesis or reflection"
    if ev.recorded_time <= hyp.recorded_time:
        return False, f"evidence {ev.id} predates the hypothesis, so it did not test it"
    return True, f"tool-verified evidence {ev.id} recorded after the hypothesis"


# =============================== service ===============================

class ReflectionService:
    def __init__(self, s: Settings, ledger, learning, capture, selfstate=None):
        self.s, self.r, self.ledger, self.learning, self.capture, self.selfstate = \
            s, s.reflection, ledger, learning, capture, selfstate
        self.last: dict = {}

    # ----- the idle pass (no model) -----

    def plan(self, model_ok: bool) -> tuple[Unit | None, str]:
        issues = find_issues(self.learning.observations(self.r.scan_observations), self.r.min_failures)
        return choose(issues, self.ledger.published(self.r.dream_max_evidence) if model_ok else {}, model_ok, self.r,
                      lambda k: self.ledger.find(k) is not None)

    def idle(self, model_ok: bool) -> dict:
        """Submit at most one unit as a background task. Already-reflected evidence is deduplicated by the ledger."""
        from humanai.cognition import stimulus
        if any(t["payload"].get("idle_unit") for t in self.ledger.queued("background")):
            out = {"submitted": None, "why": "an idle unit is already queued"}
        else:
            u, why = self.plan(model_ok)
            out = {"submitted": None, "why": why}
            if u is not None:
                act = "reflect_on_outcome" if u.kind == "issue" else "consolidate"
                t, created = self.ledger.submit(
                    u.namespace, "background",
                    stimulus(StimulusKind.timer, u.namespace, Scope(u.scope), u.description),
                    {"steps": [{"act": act, "unit": u.kind, "reason": u.description, **u.args}], "scopes": [u.scope],
                     "requires_model": u.needs_model, "idle_unit": u.kind}, dedup_key=u.dedup, max_attempts=1)
                out = ({"submitted": t["id"], "unit": u.kind, "needs_model": u.needs_model, "why": u.description}
                       if created else {"submitted": None, "why": f"already reflected on this evidence (task {t['id']})"})
        self.last = {"at": _now().isoformat(), **out}
        return out

    def summary(self) -> dict:
        return {"last_idle": self.last, "min_failures": self.r.min_failures,
                "dream_min_evidence": self.r.dream_min_evidence}

    # ----- the units (run inside a controller cycle) -----

    def handle(self, c, turn, prop, args: dict):
        if self.capture is None:
            return c._result(prop, ActStatus.skipped, args["unit"], detail="no capture service attached"), None
        res, pub = (self._issue if args["unit"] == "issue" else self._dream)(c, turn, prop, args)
        b = turn.budget  # the trace's cost: this cycle's reconciled model tokens and wall clock
        return res.model_copy(update={"observed_cost": Cost(tokens=b.tokens, seconds=round(b.elapsed(), 3), usd=0)}), pub

    def _issue(self, c, turn, prop, args):
        ns, scope = turn.task["namespace"], turn.stim.scope.value
        fam = args["family"]
        # retrieve the relevant runs: each failure must still have its nonzero-exit receipt in the ledger
        runs, episodes = [], []
        for run in args["runs"]:
            rc = next((x for x in self.ledger.receipts(run["task_id"]) if x.id == run["receipt_id"]), None)
            if rc is None or rc.kind != ReceiptKind.tool_run or rc.exit_status in (0, None):
                continue
            t = self.ledger.get(run["task_id"])
            runs.append({**run, "exit_status": rc.exit_status})
            if t and t.get("episode_id"):
                episodes.append(t["episode_id"])
        rids = [x["receipt_id"] for x in runs]
        turn.known |= set(rids) | set(episodes)
        changes = [StateChange(target="evidence", change=f"{len(runs)} failure receipt(s) of {fam} retrieved from the "
                               "ledger", evidence_id=rids[0] if rids else turn.task["id"])]
        obs = [Obs(x["receipt_id"], 0, ns, scope, x["task_id"], fam, tuple(x["argv"]), x["cwd"], FAILURE,
                   x["exit_status"], x["signature"], x["receipt_id"]) for x in runs]
        cond = common_condition(obs)
        sigs = sorted({x["signature"] or "(no error text)" for x in runs})
        if len({x["task_id"] for x in runs}) < self.r.min_failures or not supported(cond):
            why = (f"only {len(runs)} failure receipt(s) still in the ledger" if len(runs) < self.r.min_failures else
                   f"the failures share no error: {sigs}")
            q = (f"{len(runs)} runs of {fam} failed in {ns}/{scope} with different errors ({'; '.join(sigs)[:300]}). "
                 "What changed between them, and is there a common cause I cannot see in the receipts?")
            return self._question(c, turn, prop, fam, rids, episodes, why, q, changes)
        if c.reasoner is None:
            return c._result(prop, ActStatus.waiting, "reflect", detail="no reasoner configured; nothing was generated",
                             changes=changes), None
        facts = "\n".join(f"- receipt {x['receipt_id']}: `{' '.join(x['argv'])}` in {x['cwd']} -> exit "
                          f"{x['exit_status']}: {x['signature'] or '(no error text)'}" for x in runs)
        est = {k: v.label() for k, v in self.learning.estimates().items() if k.endswith(f"/{fam}")}
        prompt = (f"Repeated failures of the task family `{fam}` in one project, from independent tasks (verified "
                  f"receipts):\n{facts}\nShared by every failure: {cond}\nCapability estimates: {est or 'none'}\n"
                  "Identify the condition common to these failures that the evidence supports, propose ONE scoped "
                  "check or fix (never skipping, deselecting or silencing tests or errors), and the next step. Cite "
                  "the receipt ids you rely on. If the evidence does not support a common cause, set supported to "
                  "false and ask the question that would resolve it. Reply with JSON only.")
        out, fails = c._ask(turn, "reflect_issue", prompt, IssueOut, episodes)
        if out is None or not out.supported or (bad := grounded(out.cited_receipts, rids, self.r.min_cited)):
            why = ("invalid reflection: " + "; ".join(fails)) if out is None else \
                "the reasoner found no supported common cause" if not out.supported else f"ungrounded: {bad}"
            q = (out.question if out is not None and out.question else
                 f"{len(runs)} runs of {fam} failed with `{cond['signature']}`: what is the cause?")
            return self._question(c, turn, prop, fam, rids, episodes, why, q, changes, fails)
        cited = list(dict.fromkeys(out.cited_receipts))
        refl = Reflection(id=uuid.uuid4(), evidence_ids=cited, conclusion=out.condition, is_hypothesis=True,
                          supported_changes=[out.proposed_check], remaining_questions=[out.question] if out.question
                          else [], next_task_refs=[], validation_status=ValidationStatus.unvalidated, created_at=_now())
        content = (f"Hypothesis (unvalidated reflection on {len(runs)} failures of {fam}): {out.condition} Proposed "
                   f"check: {out.proposed_check} Next step: {out.next_step} Evidence: receipts {', '.join(cited)}.")
        ack = self._write(turn, content, MemoryKind.semantic, AttributionMode.hypothetical, "project",
                          ["reflection", "hypothesis", f"family:{fam}", "validation:unvalidated"], episodes, cited,
                          f"reflect:{refl.id}")
        if not ack.committed:
            return c._result(prop, ActStatus.failed, "reflect", detail=f"not committed: {ack.detail}",
                             changes=changes), None
        changes.append(StateChange(target="hypothesis", change=f"reflection {refl.id}: {out.proposed_check}"[:300],
                                   evidence_id=ack.memory_id))
        return c._result(prop, ActStatus.succeeded, f"hypothesis {ack.memory_id} from {len(cited)} failure receipts",
                         rc=c_receipt(ack.memory_id), evidence=cited + [ack.memory_id], changes=changes,
                         detail=f"next: {out.next_step}"[:500], uncertainty="hypothesis, unvalidated" +
                         (f"; {'; '.join(fails)}" if fails else "")), None

    def _question(self, c, turn, prop, fam, rids, episodes, why, q, changes, fails=()):
        """Insufficient evidence: no cause is invented; the question is kept (record + working-self open question)."""
        content = f"Unresolved issue in {fam}: {why}. Open question: {q}"
        ack = self._write(turn, content, MemoryKind.self_model, AttributionMode.direct, "assistant",
                          ["reflection", "question", "insufficient_evidence", f"family:{fam}"], episodes, rids,
                          f"question:{turn.task['id']}")
        if not ack.committed:
            return c._result(prop, ActStatus.failed, "reflect", detail=f"not committed: {ack.detail}",
                             changes=changes), None
        c._observe("question", ack.memory_id, key=q[:300])
        changes.append(StateChange(target="open_question", change=q[:300], evidence_id=ack.memory_id))
        return c._result(prop, ActStatus.succeeded, f"question preserved ({ack.memory_id}); no cause asserted",
                         rc=c_receipt(ack.memory_id), evidence=[x for x in rids if x] + [ack.memory_id],
                         changes=changes, detail=f"next: ask the user: {q}"[:500],
                         uncertainty=f"insufficient evidence: {why}" + (f"; {'; '.join(fails)}" if fails else "")), None

    def _dream(self, c, turn, prop, args):
        ns = turn.task["namespace"]
        recs = self.capture.store.get_memories(ns, turn.scopes, args["memory_ids"])
        recs = {k: v for k, v in recs.items() if dream_input(v)}
        if len(recs) < min(self.r.dream_min_evidence, len(args["memory_ids"])):
            return c._result(prop, ActStatus.skipped, "dream", detail=f"only {len(recs)} lived episode(s) to dream on"), None
        if c.reasoner is None:
            return c._result(prop, ActStatus.waiting, "dream", detail="no reasoner configured; nothing was generated"), None
        turn.known |= set(recs)
        text = "\n".join(f"[{k}] {v.content}" for k, v in recs.items())
        prompt = ("Dream (a hypothetical simulation, not a fact): given these observations, propose ONE hypothesis "
                  "that could explain or improve them, cite the ids it is about, and name the controlled measurement "
                  f"that would support or refute it. Reply with JSON only.\n{text}")
        out, fails = c._ask(turn, "dream", prompt, DreamOut, list(recs))
        if out is None or (bad := grounded(out.cited_ids, recs, 1)):
            return c._result(prop, ActStatus.failed, "dream", detail="invalid dream: " + ("; ".join(fails) if out is None
                                                                                          else bad)), None
        cited = list(dict.fromkeys(out.cited_ids))
        content = f"Dream hypothesis (unvalidated; not an observation): {out.hypothesis} Test: {out.test}"
        ack = self._write(turn, content, MemoryKind.semantic, AttributionMode.hypothetical, "assistant",
                          ["dream", "hypothesis", "validation:unvalidated"], cited, cited, f"dream:{turn.task['id']}")
        if not ack.committed:
            return c._result(prop, ActStatus.failed, "dream", detail=f"not committed: {ack.detail}"), None
        return c._result(prop, ActStatus.succeeded, f"dream hypothesis {ack.memory_id} linked to {len(cited)} "
                         "observation(s)", rc=c_receipt(ack.memory_id), evidence=cited + [ack.memory_id],
                         changes=[StateChange(target="hypothesis", change=out.hypothesis[:300], evidence_id=ack.memory_id)],
                         detail=f"next: test with {out.test}"[:500], uncertainty="hypothesis, unvalidated" +
                         (f"; {'; '.join(fails)}" if fails else "")), None

    def _write(self, turn, content, kind, mode, about, tags, sources, evidence, key):
        from humanai.capture import Statement
        ns = turn.task["namespace"]
        st = Statement(content=content, scope=turn.stim.scope, occurred_at=_now(), kind=kind,
                       source_actor=SourceActor.assistant, source_type="reflection",
                       attribution=Attribution(mode=mode, about=about), tags=tags,
                       sources=[x for x in sources if x], evidence=",".join(x for x in evidence if x) or None)
        ack = self.capture.remember(ns, st, f"{ns}:{key}")
        if ack.memory_id:
            turn.known.add(ack.memory_id)
        return ack

    # ----- validation of a hypothesis (example 5) -----

    def support(self, ns: str, scopes: list[Scope], hyp_id: str, evidence_id: str) -> dict:
        """Mark a hypothesis supported only through `can_support`; it stays labeled hypothetical (a new version
        tagged validation:supported, citing the evidence). Refusals change nothing and say why."""
        hyp = self.capture.store.get_memory(ns, scopes, hyp_id)
        ev = self.capture.store.get_memory(ns, scopes, evidence_id)
        if hyp is None or ev is None or "hypothesis" not in hyp.tags:
            return {"supported": False, "why": "hypothesis or evidence not found in this scope"}
        ok, why = can_support(hyp, ev)
        if not ok:
            return {"supported": False, "why": why}
        tags = [t for t in hyp.tags if not t.startswith("validation:")] + ["validation:supported"]
        ack = self.capture.correct(ns, scopes, hyp_id, f"{hyp.content} Supported by {evidence_id}.", hyp.record_version,
                                   f"{ns}:support:{hyp_id}:{evidence_id}", source_actor=SourceActor.assistant,
                                   tags=tags, evidence=evidence_id, keep_value=True,
                                   sources=[str(x) for x in hyp.provenance.source_memory_ids] + [evidence_id])
        return {"supported": ack.committed, "why": why if ack.committed else f"not committed: {ack.detail}",
                "memory_id": ack.memory_id}


def c_receipt(memory_id: str):
    from humanai.cognition import receipt
    return receipt(ReceiptKind.memory_commit, memory_id)


__all__ = ["DreamOut", "Issue", "IssueOut", "ReflectionService", "Unit", "can_support", "choose", "common_condition",
           "dream_input", "find_issues", "grounded", "supported"]
