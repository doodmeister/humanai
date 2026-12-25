"""Cognitive controller (SPEC 7.3): one bounded cycle per leased task.

stimulus -> state snapshot -> retrieve evidence -> propose -> execute act by act (budget, cancellation and
preemption checked before each) -> deterministic critic -> persist (ledger acts/receipts, working-self signals).
Handlers perform the named operation or return a clear skipped/failed/waiting status. Model-dependent handlers
return `waiting` when no reasoner is configured; every model call goes through `egress.send`.
A response may only claim an action that has a receipt in the same turn (`check_claims`, applied before delivery);
on a turn that acted, the action status is rendered from the receipts, not taken from the model's prose.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone

from pydantic import BaseModel, ValidationError

from humanai.contracts import (ActResult, ActStatus, ActType, CognitiveProposal, ContextGetOut, Cost, CriterionCheck,
                               CriticReport, FailureCategory, MemoryKind, Receipt, ReceiptKind, Reflection, Scope,
                               SourceActor, StateChange, Stimulus, StimulusKind, TaskState, ValidationStatus)
from humanai.ledger import Ledger
from humanai.settings import Layout, Settings

from . import egress as _egress
from . import tools as _tools
from .egress import Budget, BudgetExceeded, EgressRefused, ProviderFailed, Reasoner

DONE = (ActStatus.succeeded, ActStatus.skipped, ActStatus.deferred)  # a step with one of these is not re-run
MODEL_ACTS = {ActType.respond, ActType.consolidate, ActType.reflect_on_outcome}
NEEDS_CAPTURE = {ActType.inspect_conflict, ActType.record_memory, ActType.consolidate, ActType.reflect_on_outcome}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def receipt(kind: ReceiptKind, ref: str, exit_status: int | None = None, output_hash: str | None = None) -> Receipt:
    return Receipt(id=f"rcpt-{uuid.uuid4()}", kind=kind, ref=ref, exit_status=exit_status, output_hash=output_hash,
                   recorded_at=_now())


# ---------------- no claim without a receipt (SPEC 7.3) ----------------

_VERBS = {
    ReceiptKind.memory_commit: r"saved|stored|remembered|recorded|noted down|written down|corrected|updated|deleted|"
                               r"forgotten|removed",
    ReceiptKind.schedule: r"scheduled|set (?:up )?a reminder|added (?:it )?to (?:the|your) (?:schedule|calendar)",
    ReceiptKind.tool_run: r"ran|executed|run the|launched|installed",
}
# ponytail: phrase list, best effort by design (decisions.md #66/#67); on action turns the status comes from the
# receipts instead, so this only guards turns where nothing was done. Past-tense passive ("was saved") is left
# unmatched on purpose: recalling a past save is not a claim.
_SUBJECT = (r"(?:\bI(?:'ve| have|'ll| will)?|\bwe(?:'ve| have)?|\b(?:it|this|that)(?:'s| has been| was| is now| is)"
            r"|'s been|\b(?:has|have) been|\b(?:is|are) now)")
_CLAIM = {k: re.compile(rf"{_SUBJECT}\s+(?:\w+\s+){{0,2}}?(?:{v})\b", re.I) for k, v in _VERBS.items()}
_OFFER = re.compile(r"\b(?:can|could|shall|should|would|want me to|if you(?:'d)? like|let me know|do you want|"
                    r"propose|offer|not yet|haven't|have not|hasn't|has not|isn't|is not|didn't|did not|wasn't|"
                    r"was not)\b", re.I)
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")
_EQUIV = {ReceiptKind.tool_run: {ReceiptKind.tool_run, ReceiptKind.provider_run}}
_ACTIONS = (ActType.record_memory, ActType.execute_authorized_task)


def _status_line(r: ActResult) -> str:
    """The action status the user sees, from the act's own result and receipt (never from model prose)."""
    if r.status != ActStatus.succeeded or r.receipt is None:
        return f"[{r.act.value} {r.status.value}: {r.detail}]"
    rc = r.receipt
    exit_ = "" if rc.exit_status is None else f", exit status {rc.exit_status}"
    return (f"[{r.act.value} succeeded: {r.operation}; {rc.kind.value} receipt {rc.ref}{exit_}"
            f"{f'; {r.uncertainty}' if r.uncertainty else ''}]")


def check_claims(text: str, results: list[ActResult]) -> tuple[str, list[str]]:
    """Between generation and delivery (SPEC 7.3). A sentence that claims an action (saved, scheduled, ran,
    corrected, deleted...) without a succeeded act with a matching receipt in this turn is a violation and is
    replaced by an honest status. On a turn with record_memory / execute_authorized_task acts the controller owns
    the action status: every claim sentence is removed (a matching receipt may be for another target) and one line
    per act is appended, rendered from its result. Offers, negations and questions are left alone."""
    have = {r.receipt.kind for r in results if r.status == ActStatus.succeeded and r.receipt}
    acts = [r for r in results if r.act in _ACTIONS]
    out, violations = [], []
    for m in _SENTENCE.finditer(text):
        sent = m.group(0)
        kind = next((k for k, rx in _CLAIM.items() if rx.search(sent)), None)
        if kind and not _OFFER.search(sent) and not sent.rstrip().endswith("?"):
            if not (_EQUIV.get(kind, {kind}) & have):
                violations.append(sent.strip())
                sent = f" [not done: no {kind.value} receipt exists for this turn, so this was not claimed]"
            elif acts:
                sent = ""  # stated below, from the receipt
        out.append(sent)
    return "\n".join(x for x in ["".join(out).strip(), *map(_status_line, acts)] if x), violations


# ---------------- bounded repair of schema-invalid model output (SPEC 7.3) ----------------

def _json_object(raw: str):
    """A reply's JSON object, tolerating what real models add around it: a ```json fence or a line of prose
    (WP-16 incident: a real reasoner's replies arrived fenced). Raises ValueError when there is none."""
    s = raw.strip()
    try:
        return json.loads(s)
    except ValueError:
        i, j = s.find("{"), s.rfind("}")
        if i < 0 or j < i:
            raise
        return json.loads(s[i:j + 1])


def parse_with_repair[M: BaseModel](model: type[M], raw: str, ask: Callable[[str], str], max_turns: int
                                    ) -> tuple[M | None, list[str]]:
    """Validate; on failure ask ONLY for the failing top-level fields (showing only the validation error), at most
    `max_turns` times; then drop what still fails and record it. Never regenerates the whole output."""
    failures: list[str] = []
    try:
        data = _json_object(raw)
        if not isinstance(data, dict):
            raise ValueError("top level is not a JSON object")
    except ValueError as e:
        data, bad = {}, {"*": f"not a JSON object: {e}"}
    else:
        bad = None
    for turn in range(max_turns + 1):
        if bad is None:
            try:
                return model.model_validate(data), failures
            except ValidationError as e:
                bad = {str(err["loc"][0]) if err["loc"] else "*": err["msg"] for err in e.errors()}
        if turn == max_turns:
            break
        fields = sorted(bad) if "*" not in bad else sorted(model.model_fields)
        props = model.model_json_schema().get("properties", {})
        prompt = (f"Validation error: {json.dumps(bad)}. Reply with only a JSON object containing only these fields: "
                  f"{', '.join(fields)}. Field schema: {json.dumps({f: props[f] for f in fields if f in props})}")
        try:
            fix = _json_object(ask(prompt))
            data.update({k: v for k, v in fix.items() if k in fields} if isinstance(fix, dict) else {})
        except ValueError:
            pass
        bad = None
    if bad is None:  # loop ended right after a repair: validate the final data once more
        try:
            return model.model_validate(data), failures
        except ValidationError as e:
            bad = {str(err["loc"][0]) if err["loc"] else "*": err["msg"] for err in e.errors()}
    failures += [f"{k}: {v}" for k, v in bad.items()]
    try:
        return model.model_validate({k: v for k, v in data.items() if k not in bad}), failures
    except ValidationError:
        return None, failures


# ---------------- deterministic critic ----------------

def critic(prop: CognitiveProposal, res: ActResult, budget: Budget, known: set[str]) -> CriticReport:
    """Verifies receipts, exit codes, budget adherence and provenance. Nothing can turn a failed command or an
    unsupported claim into success: a failed check fails the act."""
    b = budget.s.budget
    unknown = [e for e in res.evidence_ids if e not in known]
    checks = [
        (prop.completion_criterion, res.status == ActStatus.succeeded, FailureCategory.check_failed),
        ("receipt recorded", res.receipt is not None, FailureCategory.missing_receipt),
        ("within budget", budget.calls <= b.max_model_calls and budget.tools <= b.max_tool_actions
         and budget.tokens <= budget.max_tokens, FailureCategory.budget_exceeded),
        ("evidence ids known to this turn", not unknown, FailureCategory.invalid_provenance),
    ]
    if res.receipt is not None and res.receipt.kind == ReceiptKind.tool_run:
        checks.insert(1, ("exit status 0", res.receipt.exit_status == 0, FailureCategory.nonzero_exit))
    failed = [c for c in checks if not c[1]]
    if res.status == ActStatus.failed and res.detail and "timeout" in res.detail:
        failed.insert(0, ("finished in time", False, FailureCategory.timeout))
    if res.status == ActStatus.failed and (res.detail or "").startswith("budget exceeded"):
        failed.insert(0, ("within budget", False, FailureCategory.budget_exceeded))  # stopped before the work
    return CriticReport(
        id=uuid.uuid4(), act_result_id=res.id, passed=not failed,
        checked_criteria=[CriterionCheck(criterion=c, passed=ok, evidence_ids=[res.receipt.id] if res.receipt else [])
                          for c, ok, _ in checks],
        supporting_evidence_ids=[res.receipt.id] if res.receipt and not failed else [],
        contradicting_evidence_ids=unknown, failure_category=failed[0][2] if failed else None,
        confidence_change=0.1 if not failed else -0.2,
        recommended_next="continue" if not failed else f"do not count as done: {failed[0][0]} failed")


# ---------------- the controller ----------------

@dataclass
class Turn:
    task: dict
    stim: Stimulus
    budget: Budget
    scopes: list[Scope]
    results: list[ActResult] = field(default_factory=list)
    known: set[str] = field(default_factory=set)
    packet: ContextGetOut | None = None
    reply: str | None = None
    questions: list[str] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)
    wait_state: TaskState | None = None  # waiting_for_approval / waiting_for_input when a provider run asked
    delegations: list = field(default_factory=list)  # WP-15: (provider, family, run ok, result index, receipt, unavailable)


Outcome = tuple[ActResult, dict | None]  # the act result and, for a side effect, its publication intent


class Controller:
    def __init__(self, s: Settings, layout: Layout, ledger: Ledger, *, capture=None, retrieval=None, selfstate=None,
                 reasoner: Reasoner | None = None, boundary: Callable[[str, str], None] = lambda name, task_id: None,
                 clock: Callable[[], float] = time.time):
        self.s, self.layout, self.ledger = s, layout, ledger
        self.capture, self.retrieval, self.selfstate, self.reasoner = capture, retrieval, selfstate, reasoner
        self.boundary, self.clock = boundary, clock  # boundary: crash-test seam at execution/publication points
        self.cancels: dict[str, threading.Event] = {}
        self.stopping = False
        self.goals = None  # WP-11 GoalService, attached by the daemon (plan_goal)
        self.providers: dict = {}  # WP-13 enabled provider adapters by name (delegated execution steps)
        self.learning = None  # WP-15 Learning, attached by the daemon (procedures, capability estimates, chapters)
        self.reflection = None  # WP-16 ReflectionService: idle units (issue reflection, dream)
        self.extraction = None  # WP-20 ExtractionService: preview jobs for submitted notes

    # ----- one cycle -----

    def run(self, task: dict, owner: str, preempt=None) -> TaskState:
        """`preempt`: anything with is_set(); a background cycle yields when it is set."""
        tid, pl = task["id"], task["payload"]
        stim = Stimulus.model_validate(task["stimulus"])
        lim = pl.get("limits") or {}
        budget = Budget(self.s, self.ledger, tid, task["origin"], max_tokens=lim.get("max_tokens"),
                        max_seconds=lim.get("max_seconds"))
        turn = Turn(task, stim, budget, [Scope(x) for x in pl.get("scopes") or [stim.scope.value]],
                    known={str(stim.id), *stim.source_refs})
        self.cancels[tid] = turn.cancel
        try:
            state = self._cycle(turn, owner, preempt)
        finally:
            self.cancels.pop(tid, None)
        self._learn_delegations(turn)
        self._measure_load(turn)
        t = self.ledger.get(tid)
        if t["publication"] == "pending" and self.capture is not None:  # execution finished -> publish now
            self.publish(t)
        return state

    def cancel(self, task_id: str) -> None:
        if ev := self.cancels.get(task_id):
            ev.set()

    def _cycle(self, turn: Turn, owner: str, preempt) -> TaskState:
        tid, L, lease = turn.task["id"], self.ledger, self.s.scheduler.lease_seconds
        L.heartbeat(tid, owner, lease)
        last_beat = time.monotonic()
        if turn.stim.kind in (StimulusKind.user_turn, StimulusKind.authorized_task):
            self._observe("user_request" if turn.stim.kind == StimulusKind.user_turn else "authorized_step",
                          str(turn.stim.id))
        for prop, args in self._plan(turn):
            if (stopped := self._stopped(turn, owner)) is not None:
                return stopped
            if preempt is not None and preempt.is_set() and turn.task["origin"] == "background":
                L.requeue(tid, owner, self.clock(), "preempted (foreground request or pause); will resume", True)
                return TaskState.queued
            if time.monotonic() - last_beat >= self.s.scheduler.heartbeat_seconds:
                L.heartbeat(tid, owner, lease)
                last_beat = time.monotonic()
            try:
                turn.budget.check_time()
                res, publish = self._handle(turn, prop, args)
            except BudgetExceeded as e:
                res, publish = self._result(prop, ActStatus.failed, "stopped: budget", detail=str(e)), None
            own = {res.receipt.id} if res.receipt else set()  # an act may cite its own receipt as evidence
            crit = critic(prop, res, turn.budget, turn.known | own) \
                if res.status in (ActStatus.succeeded, ActStatus.failed) else None
            L.add_act(tid, res, crit.model_dump(mode="json") if crit else None, publish)
            self.boundary("act_recorded", tid)
            turn.results.append(res)
            if res.receipt:
                turn.known.add(res.receipt.id)
            if (stopped := self._stopped(turn, owner)) is not None:
                return stopped
            if crit is not None:
                self._observe("success" if crit.passed else "failure", res.receipt.id if res.receipt else str(res.id),
                              key=None if crit.passed else (crit.failure_category or FailureCategory.other).value)
            if res.status == ActStatus.deferred:
                L.requeue(tid, owner, self.clock() + self.s.scheduler.defer_seconds, f"deferred: {res.detail}", True)
                return TaskState.queued
            if res.status == ActStatus.waiting:
                st = turn.wait_state or TaskState.waiting
                L.complete(tid, owner, st, f"{res.act.value} waiting: {res.detail}")
                return st
            if res.status == ActStatus.failed or (crit is not None and not crit.passed):
                return self._fail(turn, owner, res, crit)
        summary = turn.reply if turn.reply is not None else "; ".join(
            f"{r.act.value}: {r.status.value}" + (f" ({r.detail})" if r.detail else "") for r in turn.results)
        L.complete(tid, owner, TaskState.succeeded, summary or "nothing to do")
        return TaskState.succeeded

    def _stopped(self, turn: Turn, owner: str) -> TaskState | None:
        """User cancellation -> cancelled; daemon shutdown -> interrupted. Completed side effects are kept."""
        tid, n = turn.task["id"], len(turn.results)
        if self.ledger.cancel_requested(tid):
            self.ledger.complete(tid, owner, TaskState.cancelled, f"cancelled after {n} act(s); completed side "
                                 "effects are kept")
            return TaskState.cancelled
        if self.stopping or turn.cancel.is_set():
            self.ledger.complete(tid, owner, TaskState.interrupted, f"interrupted by shutdown after {n} act(s); "
                                 "completed side effects are kept, the rest did not run")
            return TaskState.interrupted
        return None

    def shutdown(self) -> None:
        self.stopping = True
        for ev in list(self.cancels.values()):
            ev.set()

    def _fail(self, turn: Turn, owner: str, res: ActResult, crit: CriticReport | None) -> TaskState:
        t, tid = turn.task, turn.task["id"]
        why = res.detail or (crit.recommended_next if crit else "failed")
        budget_stop = crit is not None and crit.failure_category == FailureCategory.budget_exceeded or \
            (res.detail or "").startswith(("budget exceeded", "no_egress is on"))  # retrying cannot help
        side_effect = any(r.receipt and r.receipt.kind in (ReceiptKind.tool_run, ReceiptKind.provider_run)
                          for r in turn.results)
        if t["idempotent"] and not budget_stop and not side_effect and t["attempts"] < t["max_attempts"]:
            b = self.s.scheduler
            delay = min(b.backoff_base_seconds * 2 ** (t["attempts"] - 1), b.backoff_max_seconds)
            self.ledger.requeue(tid, owner, self.clock() + delay, f"retry in {delay:g}s: {why}", False)
            return TaskState.queued
        self.ledger.complete(tid, owner, TaskState.failed, f"{res.act.value} failed: {why}")
        return TaskState.failed

    def _plan(self, turn: Turn) -> Iterator[tuple[CognitiveProposal, dict]]:
        """Explicit steps from the task payload, else: retrieve -> inspect conflict -> the state-driven next act."""
        steps = turn.task["payload"].get("steps")
        if steps:
            # a resumed task (preempted, deferred or retried) continues after the steps that already completed;
            # completed side effects are never repeated
            # steps run in order and a non-done act ends the cycle, so the done acts count the completed steps
            done = sum(a["result"].status in DONE for a in self.ledger.acts(turn.task["id"]))
            for st in steps[done:]:
                yield self._propose(turn, ActType(st["act"]), st.get("reason") or "requested step"), st
            return
        if self.retrieval is not None and turn.stim.content:
            yield self._propose(turn, ActType.retrieve_context, "every cycle retrieves evidence first"), {}
        if turn.packet is not None and turn.packet.conflicts:
            yield self._propose(turn, ActType.inspect_conflict, "the packet contains conflicting memories"), {}
        if self.selfstate is not None:
            from humanai.selfstate import next_act
            d = next_act(self.selfstate.state, self.s.selfstate, retrieved=turn.packet is not None,
                         background=turn.task["origin"] == "background")
            act, reason = (ActType.clarify, d.reason) if d.act == ActType.retrieve_context else (d.act, d.reason)
            yield self._propose(turn, act, f"{reason} {json.dumps(d.contributions)}"), {}
        else:
            yield self._propose(turn, ActType.respond, "no working self attached"), {}

    def _propose(self, turn: Turn, act: ActType, reason: str) -> CognitiveProposal:
        return CognitiveProposal(
            id=uuid.uuid4(), act=act, scope=turn.stim.scope, reason=reason, source_evidence_ids=[str(turn.stim.id)],
            expected_benefit=0.5, estimated_cost=Cost(tokens=0, seconds=0, usd=0),
            required_capabilities=["reasoner"] if act in MODEL_ACTS else [],
            completion_criterion=f"{act.value} performed with a receipt")

    def _result(self, prop: CognitiveProposal, status: ActStatus, operation: str, *, rc: Receipt | None = None,
                detail: str | None = None, evidence: list[str] = (), changes: list[StateChange] = (),
                uncertainty: str | None = None, cost: Cost | None = None) -> ActResult:
        return ActResult(id=uuid.uuid4(), proposal_id=prop.id, act=prop.act, operation=operation, status=status,
                         receipt=rc, evidence_ids=list(evidence), state_changes=list(changes),
                         observed_cost=cost or Cost(tokens=0, seconds=0, usd=0), uncertainty=uncertainty,
                         detail=detail)

    def _observe(self, kind: str, evidence: str, key: str | None = None) -> None:
        if self.selfstate is not None:
            from humanai.selfstate import Signal, SignalKind
            self.selfstate.observe(Signal(kind=SignalKind(kind), evidence_id=evidence, at=_now(), key=key))

    def _measure_load(self, turn: Turn) -> None:
        """Working-self load from measurements (WP-09 `measure_load`): context saturation of this cycle's packet,
        due queue pressure, error rate of recently finished tasks."""
        if self.selfstate is None:
            return
        from humanai.selfstate import Signal, SignalKind, measure_load
        sc = self.s.scheduler
        failed, total = self.ledger.recent_outcomes(sc.load_recent_tasks)
        load = measure_load(turn.packet.token_count if turn.packet else 0, self.s.retrieval.max_tokens,
                            self.ledger.counts()["queued_due"], sc.load_queue_capacity, failed, total)
        self.selfstate.observe(Signal(kind=SignalKind.load, evidence_id=turn.task["id"], at=_now(), magnitude=load))

    # ----- handlers -----

    def _handle(self, turn: Turn, prop: CognitiveProposal, args: dict) -> Outcome:
        act = prop.act
        if args.get("unit") and self.reflection is not None:  # WP-16: the unit decides whether it needs a model
            try:
                return self.reflection.handle(self, turn, prop, args)
            except (EgressRefused, ProviderFailed) as e:
                return self._result(prop, ActStatus.failed, act.value, detail=str(e)), None
        if args.get("extract"):  # WP-20: a submitted note's preview job
            if self.extraction is None or self.reasoner is None:
                return self._result(prop, ActStatus.waiting, "extract", detail="no extraction service or reasoner "
                                    "attached; nothing was sent"), None
            try:
                return self.extraction.handle(self, turn, prop, args)
            except (EgressRefused, ProviderFailed) as e:
                return self._result(prop, ActStatus.failed, "extract", detail=str(e)), None
        if act in MODEL_ACTS and self.reasoner is None:
            return self._result(prop, ActStatus.waiting, act.value, detail="no reasoner configured (provider adapters: "
                                "WP-13/WP-14); nothing was generated"), None
        if act in NEEDS_CAPTURE and self.capture is None:
            return self._result(prop, ActStatus.skipped, act.value, detail="no capture service attached"), None
        try:
            return getattr(self, f"h_{act.value}")(turn, prop, args)
        except (EgressRefused, ProviderFailed) as e:
            return self._result(prop, ActStatus.failed, act.value, detail=str(e)), None

    def _view(self, turn: Turn):
        from humanai.retrieval import View
        return View(turn.task["namespace"], tuple(turn.scopes), user_namespace=self.s.auth.user_namespace)

    def h_retrieve_context(self, turn: Turn, prop, args) -> Outcome:
        from humanai.retrieval import Query
        if self.retrieval is None:
            return self._result(prop, ActStatus.skipped, "retrieve", detail="no retrieval service attached"), None
        pkt = self.retrieval.context(Query(args.get("query") or turn.stim.content, self._view(turn),
                                           event_id=str(turn.stim.id)))
        turn.packet = pkt
        ids = [str(i.memory_id) for i in pkt.items]
        turn.known |= set(ids) | set(pkt.evidence_ids)
        changes = []
        if self.selfstate is not None and turn.task["origin"] == "foreground":
            from humanai.selfstate import Item, attend
            items = [Item(id=str(turn.stim.id), tokens=self.retrieval.tokens(turn.stim.content), relevance=1.0,
                          active_request=True)]
            conflicted = {str(m) for c in pkt.conflicts for m in c.memory_ids}
            items += [Item(id=str(i.memory_id), tokens=self.retrieval.tokens(i.content), relevance=max(0.0, min(1.0, i.score)),
                           conflict=str(i.memory_id) in conflicted) for i in pkt.items]
            choice = attend(items, self.selfstate.state, self.s.retrieval.max_tokens, self.s.selfstate)
            att = self.selfstate.request_focus(turn.task["namespace"], choice, f"cycle for task {turn.task['id']}",
                                               str(turn.stim.id))
            changes.append(StateChange(target="attention", change=f"{len(att.working_set)} selected, "
                                       f"{len(att.deferred)} deferred", evidence_id=str(turn.stim.id)))
        for c in pkt.conflicts:
            self._observe("conflict", str(c.memory_ids[0]))
        return self._result(prop, ActStatus.succeeded, f"context packet: {len(ids)} items, {len(pkt.conflicts)} "
                            "conflicts", rc=receipt(ReceiptKind.retrieval, str(turn.stim.id)), evidence=ids,
                            changes=changes), None

    def h_inspect_conflict(self, turn: Turn, prop, args) -> Outcome:
        """Compare canonical assertions (lifecycle, epistemic authority, provenance, time): a resolution, or
        explicit uncertainty that becomes a clarifying question. Nothing is written here."""
        from humanai.capture import AUTHORITY
        if turn.packet is None or not turn.packet.conflicts:
            return self._result(prop, ActStatus.skipped, "inspect conflict", detail="no conflict in context"), None
        c = turn.packet.conflicts[0]
        recs = self.capture.store.get_memories(turn.task["namespace"], turn.scopes, [str(m) for m in c.memory_ids])
        recs = sorted(recs.values(), key=lambda r: (r.lifecycle.value != "active", -AUTHORITY[r.epistemic_status],
                                                    -r.recorded_at.timestamp()))
        ids = [str(r.id) for r in recs]
        if len(recs) < 2:
            return self._result(prop, ActStatus.skipped, "inspect conflict", detail="conflicting records are no longer "
                                "visible"), None
        a, b = recs[0], recs[1]
        if (a.lifecycle.value == "active") != (b.lifecycle.value == "active") or \
                AUTHORITY[a.epistemic_status] != AUTHORITY[b.epistemic_status]:
            op, unc = (f"resolution: prefer {a.id} ({a.lifecycle.value}, {a.epistemic_status.value}, recorded "
                       f"{a.recorded_at:%Y-%m-%d}) over {b.id} ({b.lifecycle.value}, {b.epistemic_status.value})"), None
        else:
            q = f"Which is current: “{a.content[:80]}” or “{b.content[:80]}”?"
            op, unc = "unresolved: equal standing", f"same lifecycle and authority; needs the user: {q}"
            turn.questions.append(q)
            self._observe("question", ids[0], key=q)
        return self._result(prop, ActStatus.succeeded, op, rc=receipt(ReceiptKind.retrieval, ",".join(ids)),
                            evidence=ids, uncertainty=unc), None

    def h_clarify(self, turn: Turn, prop, args) -> Outcome:
        ws = self.selfstate.state if self.selfstate else None
        q = (args.get("question") or (turn.questions[0] if turn.questions else None)
             or (ws.open_questions[0] if ws and ws.open_questions else None)
             or f"Before I act on “{turn.stim.content[:100]}”: what outcome do you need, and is anything "
                "I recall about it out of date?")
        turn.reply = q
        return self._result(prop, ActStatus.succeeded, "clarifying question delivered with the task result",
                            rc=receipt(ReceiptKind.message_delivery, turn.task["id"]), evidence=[str(turn.stim.id)]), None

    def h_respond(self, turn: Turn, prop, args) -> Outcome:
        items = turn.packet.items if turn.packet else []
        ctx = "\n".join(f"- [{i.memory_id}] {i.content}" + (f" ({i.source})" if i.source else "") for i in items)
        cont = turn.packet.continuity if turn.packet else ""
        prompt = (f"{cont}\nRelevant memories:\n{ctx or '(none)'}\n\nRequest: {turn.stim.content}\n"
                  "Answer the request. Do not claim to have done anything you did not do, and do not report whether "
                  "anything was saved, scheduled or run: the system adds that status from its receipts.")
        reply = _egress.send(self.reasoner, prompt, s=self.s, budget=turn.budget, purpose="respond",
                             memory_ids=[str(i.memory_id) for i in items], source_ids=[str(turn.stim.id)])
        text, violations = check_claims(reply.text, turn.results)
        turn.reply = text
        return self._result(prop, ActStatus.succeeded, "response generated, claim-checked and delivered",
                            rc=receipt(ReceiptKind.message_delivery, turn.task["id"]),
                            detail=f"{len(violations)} unsupported claim(s) corrected" if violations else None,
                            cost=Cost(tokens=reply.usage.input_tokens + reply.usage.output_tokens if reply.usage else 0,
                                      seconds=0, usd=0)), None

    def _remember(self, turn: Turn, content: str, kind: MemoryKind, actor: SourceActor, idem: str, **kw):
        from humanai.capture import Statement
        st = Statement(content=content, scope=Scope(kw.pop("scope", turn.stim.scope)), occurred_at=_now(), kind=kind,
                       source_actor=actor, source_type="cognition", **kw)
        return self.capture.remember(turn.task["namespace"], st, idem)

    def h_record_memory(self, turn: Turn, prop, args) -> Outcome:
        ack = self._remember(turn, args.get("content") or turn.stim.content, MemoryKind(args.get("kind", "episodic")),
                             SourceActor(args.get("source_actor", "user" if turn.stim.kind == StimulusKind.user_turn
                                                                     else "assistant")),
                             f"{turn.task['namespace']}:task:{turn.task['id']}:{args.get('key', 'record')}",
                             scope=args.get("scope", turn.stim.scope.value))
        if not ack.committed or not ack.memory_id:
            return self._result(prop, ActStatus.failed, "record memory", detail=f"not committed: {ack.resolution} "
                                f"{ack.detail}".strip()), None
        return self._result(prop, ActStatus.succeeded, f"memory committed ({ack.resolution}, v{ack.version}, "
                            f"indexing {ack.indexing.value})", rc=receipt(ReceiptKind.memory_commit, ack.memory_id),
                            evidence=[ack.memory_id], uncertainty=None if ack.indexing.value == "indexed" else
                            f"indexing {ack.indexing.value}"), None

    class _Summary(BaseModel):
        summary: str
        source_ids: list[str]

    class _Reflect(BaseModel):
        conclusion: str
        is_hypothesis: bool = True
        remaining_questions: list[str] = []

    def _ask(self, turn: Turn, purpose: str, prompt: str, schema: type[BaseModel], ids: list[str],
             source_ids: list[str] | None = None, max_tokens: int | None = None):
        js = schema.model_json_schema()
        # schema-constrained by instruction: the reasoners take one prompt (provider-native structured output is
        # not wired), so the schema travels in it (WP-16 incident: without it real replies missed fields)
        prompt = (f"{prompt}\n\nReply with only a JSON object (no prose, no code fence) that validates against this "
                  f"JSON Schema:\n{json.dumps(js)}")
        raw = _egress.send(self.reasoner, prompt, s=self.s, budget=turn.budget, purpose=purpose, memory_ids=ids,
                           source_ids=source_ids or [str(turn.stim.id)], schema=js, max_tokens=max_tokens).text
        return parse_with_repair(schema, raw, lambda fix: _egress.send(
            self.reasoner, fix, s=self.s, budget=turn.budget, purpose=f"{purpose}:repair", schema=js,
            source_ids=source_ids or (), max_tokens=max_tokens).text,
            self.s.cognition.max_repair_turns)

    def h_consolidate(self, turn: Turn, prop, args) -> Outcome:
        items = turn.packet.items if turn.packet else []
        ids = args.get("memory_ids") or [str(i.memory_id) for i in items]
        recs = self.capture.store.get_memories(turn.task["namespace"], turn.scopes, ids)
        if len(recs) < 2:
            return self._result(prop, ActStatus.skipped, "consolidate", detail="fewer than two related episodes"), None
        text = "\n".join(f"[{i}] {r.content}" for i, r in recs.items())
        out, fails = self._ask(turn, "consolidate", f"Summarize these related episodes; cite source_ids.\n{text}",
                               self._Summary, list(recs))
        if out is None or not set(out.source_ids) <= set(recs) or not out.source_ids:
            return self._result(prop, ActStatus.failed, "consolidate", detail=f"invalid summary: {fails or 'unknown '
                                'source ids'}"), None
        ack = self._remember(turn, out.summary, MemoryKind.episodic, SourceActor.assistant,
                             f"{turn.task['namespace']}:task:{turn.task['id']}:consolidate",
                             requested_status="generated_summary", tags=["consolidation"],
                             evidence=",".join(out.source_ids))
        if not ack.committed:
            return self._result(prop, ActStatus.failed, "consolidate", detail=f"not committed: {ack.detail}"), None
        return self._result(prop, ActStatus.succeeded, "consolidated summary committed",
                            rc=receipt(ReceiptKind.memory_commit, ack.memory_id), evidence=out.source_ids,
                            uncertainty="; ".join(fails) or None), None

    def h_reflect_on_outcome(self, turn: Turn, prop, args) -> Outcome:
        prior = [r for r in turn.results if r.receipt]
        if not prior and args.get("task_id"):  # reflect on an earlier task's outcome
            prior = [a["result"] for a in self.ledger.acts(args["task_id"]) if a["result"].receipt]
        ev = [r.receipt.id for r in prior if r.receipt]
        if not ev:
            return self._result(prop, ActStatus.skipped, "reflect", detail="no outcome with a receipt to reflect on"), None
        facts = "\n".join(f"- {r.act.value}: {r.status.value}, {r.operation}; {r.detail or ''}" for r in prior)
        out, fails = self._ask(turn, "reflect_on_outcome", f"Compare the outcome to what was expected.\n{facts}",
                               self._Reflect, [])
        if out is None:
            return self._result(prop, ActStatus.failed, "reflect", detail=f"invalid reflection: {fails}"), None
        refl = Reflection(id=uuid.uuid4(), evidence_ids=ev, conclusion=out.conclusion, is_hypothesis=out.is_hypothesis,
                          remaining_questions=out.remaining_questions, validation_status=ValidationStatus.unvalidated,
                          created_at=_now())
        ack = self._remember(turn, refl.conclusion, MemoryKind.self_model, SourceActor.assistant,
                             f"{turn.task['namespace']}:task:{turn.task['id']}:reflect", tags=["reflection"],
                             evidence=",".join(ev))
        if not ack.committed:
            return self._result(prop, ActStatus.failed, "reflect", detail=f"not committed: {ack.detail}"), None
        return self._result(prop, ActStatus.succeeded, f"reflection {refl.id} committed",
                            rc=receipt(ReceiptKind.memory_commit, ack.memory_id), evidence=ev,
                            uncertainty="; ".join(fails) or None), None

    def h_plan_goal(self, turn: Turn, prop, args) -> Outcome:
        """Advance a goal (WP-11 executive pass, deterministic): reconcile finished runs, recompute ready/blocked,
        queue ready steps. The plan receipt names the goal version it acted on."""
        if self.goals is None:
            return self._result(prop, ActStatus.skipped, "plan goal", detail="no goal service attached"), None
        gid = args.get("goal_id") or next(iter(turn.stim.source_refs), None)
        g = self.goals.get(turn.task["namespace"], turn.scopes, gid) if gid else None
        if g is None:
            return self._result(prop, ActStatus.failed, "plan goal", detail=f"no goal {gid} in this scope"), None
        changes = [c for c in self.goals.advance() if c.startswith(str(g.id))]
        g = self.goals.get(turn.task["namespace"], turn.scopes, gid)
        a = self.goals.status(g)
        return self._result(prop, ActStatus.succeeded, f"goal {g.id} v{g.version} {g.status.value}: "
                            f"{len(changes)} change(s)" + (f"; {'; '.join(a.reasons)}" if a.reasons else ""),
                            rc=receipt(ReceiptKind.plan, f"{g.id}@v{g.version}"),
                            changes=[StateChange(target="goal", change=c, evidence_id=str(g.id)) for c in changes]), None

    def h_propose_procedure(self, turn: Turn, prop, args) -> Outcome:
        """WP-15: procedures are learned from verified failed-then-repaired runs (never from a model's proposal);
        this act reports the scoped procedures that exist, with their state and evidence, or says there are none."""
        if self.learning is None:
            return self._result(prop, ActStatus.skipped, "propose procedure", detail="no learning service attached"), None
        rows = self.learning.procedures(turn.task["namespace"], turn.stim.scope.value, args.get("family"))
        if not rows:
            return self._result(prop, ActStatus.skipped, "propose procedure", detail="no procedure learned here yet: "
                                "procedures come from a verified failed-then-repaired run in this namespace/scope"), None
        return self._result(prop, ActStatus.succeeded, f"{len(rows)} procedure(s): " + "; ".join(
            f"{r['family']} {r['state']}" for r in rows), rc=receipt(ReceiptKind.retrieval, ",".join(
                r["memory_id"] for r in rows)), changes=[StateChange(target="procedure", change=f"{r['family']}: "
                                                                     f"{r['state']}", evidence_id=r["memory_id"])
                                                         for r in rows]), None

    def h_defer(self, turn: Turn, prop, args) -> Outcome:
        return self._result(prop, ActStatus.deferred, "rescheduled", detail=args.get("reason") or prop.reason), None

    def h_execute_authorized_task(self, turn: Turn, prop, args) -> Outcome:
        """A local command inside the run's grant. The receipt and the publication intent commit together."""
        if args.get("provider"):
            return self._delegate(turn, prop, args)
        turn.budget.take_tool()
        grant = _tools.Grant(tuple(args.get("grant", {}).get("roots", ())), tuple(args.get("grant", {}).get("allowlist", ())))
        adv, notes, changes = None, [], []
        if self.learning is not None:  # WP-15: a learned procedure may move the run to the project root
            try:
                adv = self.learning.before_run(turn.task["namespace"], turn.stim.scope.value, turn.task["id"],
                                               list(args["argv"]), args["cwd"], grant.roots,
                                               apply=turn.task["payload"].get("procedures", True), fam=args.get("family"))
            except Exception as e:  # never silent: reported on the act
                notes.append(f"learning unavailable before the run ({type(e).__name__}: {e})")
        cwd = adv.cwd if adv is not None else args["cwd"]
        if adv is not None and adv.procedure_id:
            changes.append(StateChange(target="procedure", change=adv.reason, evidence_id=adv.procedure_id))
        try:
            run = _tools.run(self.s, self.layout, args["argv"], cwd, grant,
                             timeout=min(args.get("timeout") or self.s.tools.timeout_seconds,
                                         max(turn.budget.remaining_seconds(), 0.001)), cancel=turn.cancel)
        except _tools.ToolDenied as e:
            if adv is not None:
                self._learn_run(turn, args, adv, "denied", None, "", "", None, grant, notes, denied=str(e))
            return self._result(prop, ActStatus.failed, "execute", detail=f"denied: {e}", changes=changes,
                                uncertainty="; ".join(notes) or None), None
        self.boundary("executed", turn.task["id"])
        rc = receipt(ReceiptKind.tool_run, f"{run.argv[0]} pid {run.pid}", run.exit_status, run.output_hash)
        ok = run.status == "exited" and run.exit_status == 0
        detail = None if ok else (f"{run.status}" if run.status != "exited" else
                                  f"exit {run.exit_status}: {run.stderr.strip()[-300:]}")
        if adv is not None:
            changes += self._learn_run(turn, args, adv, run.status, run.exit_status, run.stderr, run.stdout, rc.id,
                                       grant, notes)
        publish = {"namespace": turn.task["namespace"], "scope": turn.stim.scope.value, "receipt_id": rc.id,
                   "evidence": rc.id,
                   "content": f"Ran {json.dumps(run.argv)} in {run.cwd}: {run.status}"
                              f"{'' if run.exit_status is None else f', exit {run.exit_status}'}; output sha256 "
                              f"{run.output_hash[:16]} ({run.seconds:.1f}s)",
                   "exit_status": run.exit_status}
        unc = "; ".join(([adv.reason] if adv is not None and adv.applied and adv.state != "active" else []) + notes)
        return self._result(prop, ActStatus.succeeded if ok else ActStatus.failed, f"ran {run.argv[0]} ({run.status})",
                            rc=rc, detail=detail, evidence=[rc.id], changes=changes, uncertainty=unc or None,
                            cost=Cost(tokens=0, seconds=run.seconds, usd=0)), publish

    def _learn_run(self, turn: Turn, args: dict, adv, status: str, exit_status, stderr: str, stdout: str,
                   receipt_id: str | None, grant, notes: list[str], denied: str | None = None) -> list[StateChange]:
        """WP-15: the verified outcome feeds capability estimates, procedure lifecycle and repair learning."""
        try:
            got = self.learning.after_run(turn.task["namespace"], turn.stim.scope.value, turn.task["id"],
                                          list(args["argv"]), adv, status, exit_status, stderr, stdout, receipt_id,
                                          grant.roots, denied=denied)
        except Exception as e:
            notes.append(f"learning not recorded ({type(e).__name__}: {e})")
            return []
        return [StateChange(target="learning", change=c, evidence_id=receipt_id) for c in got]

    def _learn_delegations(self, turn: Turn) -> None:
        """WP-15: a delegated run's capability outcome is judged by the task's later check steps (tool receipts),
        never by the provider's own report; without a check it is recorded as unverified."""
        if self.learning is None:
            return
        for name, fam, run_ok, idx, rid, unavailable in turn.delegations:
            later = [r for r in turn.results[idx + 1:] if r.receipt and r.receipt.kind == ReceiptKind.tool_run]
            try:
                self.learning.observe_delegation(name, fam, run_ok, [r.status == ActStatus.succeeded for r in later],
                                                 unavailable, "" if run_ok else "provider run failed", rid)
            except Exception:  # the act results already carry the outcome; reported in the daemon log, not hidden
                logging.getLogger(__name__).exception("learning: delegated outcome of %s not recorded", name)

    def _delegate(self, turn: Turn, prop, args) -> Outcome:
        """Orchestrator mode (SPEC 9): a bounded task delegated to an enabled provider adapter, through the egress
        door. Its outcome is judged by the task's own check step (a tool receipt), never by the model's claim. A
        provider request for approval/input suspends the task (`waiting_for_*`, nothing executed); after a human
        decision (or expiry = reject) the same step resumes the provider session with exactly that action allowed
        or denied."""
        from humanai.contracts import RunState
        from humanai.providers.base import DelegationRefused, RunSpec
        name, tid = args["provider"], turn.task["id"]
        ad = self.providers.get(name)
        if ad is None:
            turn.delegations.append((name, args.get("family") or "delegated-task", False, len(turn.results), None, True))
            return self._result(prop, ActStatus.failed, "delegate", detail=f"provider {name!r} is not enabled or not "
                                "available ([providers] enabled; `humanai doctor`)"), None
        g = args.get("grant") or {}
        roots = tuple(g.get("roots", ()))
        try:
            _tools.authorize(self.s, _tools.Grant(roots, ()))
            tools = ad.grant_tools(g.get("tools", ()))
            if not _tools._within(_tools._norm(args["cwd"]), roots):
                raise _tools.ToolDenied(f"working directory {args['cwd']} is not inside the granted roots")
        except Exception as e:  # ToolDenied / GrantDenied: nothing started
            return self._result(prop, ActStatus.failed, "delegate", detail=f"denied: {e}"), None
        prompt, decisions, resume = args["prompt"], {}, None
        if (d := ad.store.decision(tid)) is not None:  # resuming after a human decision (or expiry)
            ad.store.consume(d["id"])
            ok, resume = d["status"] == "approved", d["session_id"]
            if d["kind"] == "input":
                decisions[d["action_key"]] = (False, "answered by the user in the next message")
                prompt = f"The user answered your question: {d['reason']}" if ok and d["reason"] else \
                    "The user did not answer your question; continue without it."
            else:
                decisions[d["action_key"]] = (ok, "" if ok else f"Rejected by the user ({d['reason'] or d['status']});"
                                              " do not retry this action.")
                prompt = ("The user approved the action you requested; continue the task." if ok else
                          "The user rejected the action you requested; continue the task without it.")
        pl = turn.task["payload"]
        spec = RunSpec(kind="execution", prompt=prompt, cwd=args["cwd"], roots=roots, allowed_tools=tools,
                       model=args.get("model"), task_id=tid, namespace=turn.task["namespace"],
                       scopes=tuple(x.value for x in turn.scopes), origin=turn.task["origin"],
                       depth=int(pl.get("depth", 0)) + 1, parent_run_id=pl.get("parent_run_id"), resume=resume,
                       decisions=decisions, timeout=min(args.get("timeout") or self.s.providers.run_timeout_seconds,
                                                         max(turn.budget.remaining_seconds(), 0.001)))
        bound = ad.bind(spec, turn.cancel,
                        lambda: RunState.cancelled if self.ledger.cancel_requested(tid) else RunState.interrupted)
        cap = turn.budget.max_tokens - turn.budget.tokens - _egress.estimate_tokens(self.s, prompt) - 1
        try:
            reply = _egress.send(bound, prompt, s=self.s, budget=turn.budget, purpose=f"execute:{name}",
                                 source_ids=[str(turn.stim.id)], max_tokens=max(cap, 1))
        except DelegationRefused as e:
            return self._result(prop, ActStatus.failed, "delegate", detail=str(e)), None
        r = reply.run
        self.boundary("executed", tid)
        rc = receipt(ReceiptKind.provider_run, f"{name} run {r.run_id} session {r.session_id}")
        cost = Cost(tokens=(r.usage.input_tokens + r.usage.output_tokens) if r.usage else 0,
                    seconds=float(r.meta.get("duration_ms") or 0) / 1000, usd=(r.usage.usd or 0) if r.usage else 0)
        if r.request is not None:
            q = r.request
            turn.wait_state = TaskState.waiting_for_input if q.kind.value == "input" else TaskState.waiting_for_approval
            return self._result(prop, ActStatus.waiting, f"{name} run {r.run_id} waiting",
                                detail=f"{q.kind.value} request {q.id}: {q.target} (expires {q.expires_at:%H:%M:%S}Z; "
                                       f"`humanai approve {q.id}` or `humanai reject {q.id}`); nothing executed",
                                rc=rc, evidence=[rc.id], cost=cost), None
        ok = r.state == RunState.completed
        if r.state in (RunState.completed, RunState.failed):  # cancelled/interrupted say nothing about capability
            turn.delegations.append((name, args.get("family") or "delegated-task", ok, len(turn.results), rc.id, False))
        publish = {"namespace": turn.task["namespace"], "scope": turn.stim.scope.value, "receipt_id": rc.id,
                   "source_actor": "provider",
                   "content": f"Delegated to {name} (run {r.run_id}, session {r.session_id}) in {args['cwd']}: "
                              f"{r.state.value}" + (f" ({r.error})" if r.error else "") + f"; reported: {r.text[:300]}"}
        return self._result(prop, ActStatus.succeeded if ok else ActStatus.failed, f"delegated to {name} "
                            f"({r.state.value})", rc=rc, evidence=[rc.id], cost=cost,
                            detail=None if ok else f"{r.state.value}: {r.error}",
                            uncertainty="the provider's report is a claim; the task's check step judges the result"
                            ), publish

    # ----- publication (execution finished -> memory published), idempotent -----

    def publish_pending(self) -> list[dict]:
        out = []
        for t in self.ledger.pending_publications():
            out.append(self.publish(t))
        return out

    def publish(self, t: dict) -> dict:
        from humanai.capture import Statement
        p = t["publish"]
        st = Statement(content=p["content"], scope=Scope(p["scope"]), occurred_at=_now(), kind=MemoryKind.episodic,
                       source_actor=SourceActor(p.get("source_actor", "tool")), source_type="cognition:outcome",
                       verified_receipt=p.get("receipt_id"), evidence=p.get("evidence"), tags=["outcome"])
        try:
            ack = self.capture.remember(p["namespace"], st, f"{p['namespace']}:publish:{t['id']}")
        except Exception as e:  # stays pending; retried on the next pass / restart
            logging.getLogger(__name__).warning("publication of task %s left pending", t["id"], exc_info=True)
            return {"task_id": t["id"], "publication": "pending", "detail": f"{type(e).__name__}: {e}"}
        self.boundary("published", t["id"])
        ok = ack.committed and ack.memory_id is not None
        self.ledger.mark_published(t["id"], ack.memory_id, ok, None if ok else f"publication failed: {ack.detail}")
        if ok and not ack.event_replayed and self.learning is not None:  # WP-15: chapters after meaningful change
            try:
                self.learning.on_published(p["namespace"], p["scope"], ack.memory_id, p.get("receipt_id"))
            except Exception:  # the episode is published; reported in the daemon log, chapter retried next time
                logging.getLogger(__name__).exception("learning: chapter trigger failed for task %s", t["id"])
        return {"task_id": t["id"], "publication": "published" if ok else "failed", "episode_id": ack.memory_id,
                "replayed": ack.event_replayed}


def stimulus(kind: StimulusKind, namespace: str, scope: Scope, content: str, refs: list[str] = ()) -> dict:
    return Stimulus(id=uuid.uuid4(), kind=kind, namespace=namespace, scope=scope, occurred_at=_now(), content=content,
                    source_refs=list(refs)).model_dump(mode="json")


__all__ = ["Controller", "Budget", "BudgetExceeded", "EgressRefused", "Reasoner", "check_claims", "critic",
           "parse_with_repair", "stimulus"]
