"""Executive goals, commitments and replanning (SPEC 7.6, 7.4, 3.3, 8.1 example 4).

Goals are canonical in Neo4j (written only through the capture door); their runs are ledger tasks executed by the
WP-10 controller with the local tool executor. The executive pass is deterministic (no model):

- validate references and cycles on every client write (`upsert`), diagnosing missing ids;
- assess each active goal: ready, or blocked with reasons and what would unblock it (`assess`, pure);
- reconcile each goal's latest run exactly once (`outcome_ids` lists reconciled runs): success needs the
  receipts' checks AND the declared outputs; failure blocks dependents and parents; an interrupted
  (uncertain) run blocks instead of re-running;
- submit ready steps as background tasks with a stable dedup key per run, serializing steps that write the
  same paths; a revised step invalidates its obsolete queued run; succeeded goals are never re-run.

Commitments are active prospective memories with a due time (`valid_from`) or an event condition (tag
`when:goal:<goal id>:<status>`). Each is delivered once: a ledger task deduplicated by the commitment id,
a line in `data/notifications.jsonl` (deduplicated by task id, so a crash between writing and committing
cannot repeat it) and an SSE event; one that came due before this process started is labeled missed.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from humanai.contracts import (Authorization, Goal, GoalStatus, GoalStep, Lifecycle, MemoryRecord, ReceiptKind,
                               Scope, StimulusKind, TaskState)
from humanai.settings import Layout, Settings

LIVE = {TaskState.queued, TaskState.leased, TaskState.running, TaskState.waiting, TaskState.waiting_for_approval,
        TaskState.waiting_for_input}
EXECUTIVE_ONLY = {GoalStatus.succeeded, GoalStatus.failed}  # derived from verified outcomes, never set by clients
PASS_STATUSES = (GoalStatus.active, GoalStatus.blocked, GoalStatus.paused)
WHEN_GOAL = "when:goal:"


class GoalError(ValueError):
    """A diagnosed invalid goal write; nothing was written."""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details = details or {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def step_hash(step: GoalStep | None) -> str | None:
    return hashlib.sha256(step.model_dump_json().encode()).hexdigest()[:16] if step else None


def _paths(g: Goal, attr: str) -> list[Path]:
    return [Path(g.step.cwd, p) for p in getattr(g.step, attr)] if g.step else []


def _norm(p: Path) -> str:
    return os.path.normcase(os.path.realpath(p))


# ---------------- pure checks ----------------

def find_cycle(start: Goal, lookup: Callable[[str], Goal | None]) -> list[str] | None:
    """A cycle through `start` over child and dependency edges (both mean "needs"), as an id path."""
    sid = str(start.id)
    stack = [(str(t), [sid, str(t)]) for t in [*start.child_ids, *start.depends_on]]
    seen: set[str] = set()
    while stack:
        cur, path = stack.pop()
        if cur == sid:
            return path
        if cur in seen:
            continue
        seen.add(cur)
        g = lookup(cur)
        if g is not None:
            stack += [(str(t), [*path, str(t)]) for t in [*g.child_ids, *g.depends_on]]
    return None


@dataclass
class Assessment:
    ready: bool
    reasons: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    hard: bool = False  # needs intervention: canonical status `blocked`
    complete: bool = False  # a goal without its own step whose required children all succeeded


def assess(g: Goal, look: dict[str, Goal], run: dict | None, now: datetime, disputed: dict[str, str]) -> Assessment:
    """Why `g` can or cannot run now. `look`: referenced goals by id (absent = missing/deleted); `run`: its latest
    run task; `disputed`: source ref -> lifecycle for refs that are disputed or superseded."""
    a = Assessment(ready=False)

    def block(reason: str, hint: str, hard: bool = True) -> None:
        a.reasons.append(reason)
        a.hints.append(hint)
        a.hard = a.hard or hard

    if g.status in (GoalStatus.succeeded, GoalStatus.failed, GoalStatus.cancelled):
        block(f"goal is {g.status.value}", "upsert a revised version with status active to work on it again"
              if g.status != GoalStatus.succeeded else "nothing to do", hard=False)
        if run and g.status == GoalStatus.failed:
            a.reasons[-1] += f": {run['summary']}"
        return a
    if g.status == GoalStatus.paused:
        block("paused by the user", "set status active to resume", hard=False)
    if g.status == GoalStatus.proposed:
        block("proposed, not active", "set status active (and grant authorization for a step) to run it", hard=False)
    pending_children = 0
    for kind, ids in (("child", g.child_ids), ("dependency", g.depends_on)):
        for x in map(str, ids):
            c = look.get(x)
            if c is None:
                block(f"{kind} {x} is missing or deleted",
                      f"remove {x} from {'child_ids' if kind == 'child' else 'depends_on'} or recreate it")
            elif c.status == GoalStatus.cancelled and kind == "child":
                continue  # dropped by the user: no longer a required outcome
            elif c.status == GoalStatus.cancelled:
                block(f"dependency {x} was cancelled", f"remove {x} from depends_on or re-activate it")
            elif c.status == GoalStatus.failed:
                block(f"{kind} {x} failed", f"repair {x} (upsert a revised step with status active) or cancel it")
            elif c.status == GoalStatus.blocked:
                block(f"{kind} {x} is blocked", f"see goal_status for {x}")
            elif c.status != GoalStatus.succeeded:
                pending_children += kind == "child"
                block(f"waiting for {kind} {x} ({c.status.value})", f"{x} must succeed first", hard=False)
    for ref, lc in disputed.items():
        block(f"source requirement {ref} is {lc} (contradictory or changed user requirement)",
              "resolve it (memory_correct) or revise the goal's source_refs")
    if g.step is None:
        if not [c for c in g.child_ids if (x := look.get(str(c))) is None or x.status != GoalStatus.cancelled]:
            block("nothing to run or verify", "add a step or child goals")
        a.complete = not a.reasons and g.status in (GoalStatus.active, GoalStatus.blocked)
        return a
    if g.authorization != Authorization.granted:
        block(f"step authorization is {g.authorization.value}",
              "the user grants it: upsert with authorization granted and authorization_refs")
    if g.due_at is not None and g.due_at > now:
        block(f"not due until {g.due_at.isoformat()}", "runs once it is due", hard=False)
    if not a.reasons:  # preconditions are checked once dependencies (which may create them) are done
        for p in _paths(g, "requires"):
            if not p.exists():
                block(f"precondition failed: {p} does not exist", "create it, or revise the step's requires")
    if run is not None and TaskState(run["state"]) in LIVE:
        block(f"run {run['id']} is {run['state']}", "wait for it", hard=False)
    elif run is not None and g.status == GoalStatus.blocked and run["state"] != TaskState.succeeded.value:
        uncertain = run["state"] == TaskState.interrupted.value
        block(f"last run {run['id']} {run['state']}: {run['summary']}",
              "verify its side effects, then set status active to run again" if uncertain
              else "set status active to run again, or revise the step")
    a.ready = not a.reasons and g.status == GoalStatus.active
    return a


# ---------------- the service ----------------

class GoalService:
    def __init__(self, s: Settings, layout: Layout, capture, ledger, *, owner: str, controller=None,
                 started_at: datetime | None = None, notify: Callable[[dict], None] = lambda note: None,
                 cancel: Callable[[str], object] | None = None, clock: Callable[[], datetime] = _now):
        self.s, self.layout, self.capture, self.ledger = s, layout, capture, ledger
        self.store = capture.store
        self.owner, self.controller, self.notify, self.clock = owner, controller, notify, clock
        self.cancel = cancel or ledger.request_cancel  # the daemon passes the scheduler's (kills a running tool)
        self.started_at = started_at or clock()  # a commitment due before this is delivered labeled missed
        self._lock = threading.Lock()  # one executive pass at a time (daemon tick, API, plan_goal act)
        self._next = 0.0
        self.last: dict = {}

    # ----- client writes (goal_upsert) -----

    def get(self, namespace: str, scopes, goal_id: str) -> Goal | None:
        return self.store.get_goal(namespace, scopes, str(goal_id))

    def upsert(self, goal: Goal, expected_version: int | None) -> Goal:
        """Validate a client write (references, cycles, executive-only fields), commit it through the capture door,
        then apply its consequences (cancel cascade, invalidated runs) and advance."""
        ns, gid = goal.namespace, str(goal.id)
        if goal.status in EXECUTIVE_ONLY:
            raise GoalError(f"status {goal.status.value} is set only from verified outcomes (runs, checks), not by "
                            "a client", {"field": "status"})
        cur = self.store.get_goals(ns, [gid]).get(gid)
        if expected_version is not None and cur is None:
            raise GoalError(f"goal {gid} does not exist; create it without expected_version", {"goal_id": gid})
        refs = {str(x) for x in [*goal.child_ids, *goal.depends_on]}
        found = self.store.get_goals(ns, refs)
        missing_c = [str(x) for x in goal.child_ids if str(x) not in found]
        missing_d = [str(x) for x in goal.depends_on if str(x) not in found]
        if missing_c or missing_d:
            raise GoalError("unknown goal references: " + "; ".join(
                f"{k} {', '.join(v)}" for k, v in (("child", missing_c), ("dependency", missing_d)) if v),
                {"missing_child_ids": missing_c, "missing_dependency_ids": missing_d})
        other = [str(c) for c in goal.child_ids if found[str(c)].parent_id not in (None, goal.id)]
        if other:
            raise GoalError(f"children already belong to another parent: {', '.join(other)}", {"child_ids": other})
        if goal.parent_id is not None and str(goal.parent_id) not in self.store.get_goals(ns, [str(goal.parent_id)]):
            raise GoalError(f"unknown parent {goal.parent_id}", {"missing_parent_id": str(goal.parent_id)})
        cache: dict[str, Goal | None] = {**found}

        def lookup(x: str) -> Goal | None:
            if x not in cache:
                cache[x] = self.store.get_goals(ns, [x]).get(x)
            return cache[x]
        if cyc := find_cycle(goal, lookup):
            raise GoalError(f"dependency cycle: {' -> '.join(cyc)}", {"cycle": cyc})
        now = self.clock()
        keep = {"run_ids": cur.run_ids, "outcome_ids": cur.outcome_ids, "created_at": cur.created_at} if cur else \
            {"run_ids": [], "outcome_ids": [], "version": 1}
        new = goal.model_copy(update={**keep, "updated_at": now})
        w = self.capture.commit_goal(new, expected_version)
        new = new.model_copy(update={"version": w.version})
        with self._lock:
            if new.status in (GoalStatus.cancelled, GoalStatus.paused):
                self._halt(new, cascade=new.status == GoalStatus.cancelled)
        self.advance()
        return self.store.get_goal(ns, list(Scope), gid) or new

    def _halt(self, g: Goal, cascade: bool) -> None:
        """Pause/cancel: queued runs are invalidated (a running one finishes; cancel stops it at its next
        boundary); a cancelled goal cancels its unfinished descendants. Completed side effects are kept."""
        run = self.ledger.get(g.run_ids[-1]) if g.run_ids else None
        if run and (run["state"] == TaskState.queued.value or (cascade and TaskState(run["state"]) in LIVE)):
            self.cancel(run["id"])
        if cascade:
            for c in self.store.get_goals(g.namespace, [str(x) for x in g.child_ids]).values():
                if c.status not in (GoalStatus.succeeded, GoalStatus.failed, GoalStatus.cancelled):
                    if (c2 := self._save(c, status=GoalStatus.cancelled)) is not None:
                        self._halt(c2, cascade=True)

    # ----- status (goal_status) -----

    def status(self, g: Goal) -> Assessment:
        refs = [str(x) for x in [*g.child_ids, *g.depends_on]]
        run = self._run(g)
        a = assess(g, self.store.get_goals(g.namespace, refs), run, self.clock(), self._disputed(g))
        if run is not None and str(run["id"]) not in {str(x) for x in g.outcome_ids} and \
                TaskState(run["state"]) not in LIVE:  # read-only: the next executive pass accounts for it
            a.ready = False
            a.reasons.insert(0, f"run {run['id']} finished ({run['state']}); its outcome is being reconciled")
            a.hints.insert(0, "check again in a few seconds")
        return a

    def _run(self, g: Goal) -> dict | None:
        return self.ledger.get(g.run_ids[-1]) if g.run_ids else None

    def _disputed(self, g: Goal) -> dict[str, str]:
        ids = []
        for r in g.source_refs:
            try:
                ids.append(str(uuid.UUID(r)))
            except ValueError:
                continue  # not a memory id (e.g. an event or receipt ref)
        recs = self.store.get_memories(g.namespace, list(Scope), ids) if ids else {}
        return {i: r.lifecycle.value for i, r in recs.items()
                if r.lifecycle in (Lifecycle.disputed, Lifecycle.superseded)}

    # ----- the executive pass -----

    def tick(self) -> dict | None:
        """Daemon loop: at most every `goals.check_seconds`; in-process, never a model call, never activity."""
        if time.monotonic() < self._next:
            return None
        self._next = time.monotonic() + self.s.goals.check_seconds
        out = {"goals": self.advance(), "commitments": self.check_commitments()}
        self.last = {"at": time.time(), **out}
        return out

    def advance(self) -> list[str]:
        """Repeat the pass until nothing changes (bounded): leaves first, so parents see fresh child states."""
        changes: list[str] = []
        with self._lock:
            for _ in range(3):
                step = self._pass()
                changes += step
                if not step:
                    break
        return changes

    def _pass(self) -> list[str]:
        goals = self.store.goals_by_status([x.value for x in PASS_STATUSES], self.s.goals.max_goals_per_pass)
        goals.sort(key=lambda g: (bool(g.child_ids), -g.priority, str(g.id)))
        busy: dict[str, str] = {}  # normalized written path -> goal id of a live run (conflict serialization)
        for g in goals:
            run = self._run(g)
            if run and TaskState(run["state"]) in LIVE:
                busy.update({_norm(p): str(g.id) for p in _paths(g, "produces")})
        changes: list[str] = []
        for g in goals:
            changes += self._one(g, busy)
        return changes

    def _one(self, g: Goal, busy: dict[str, str]) -> list[str]:
        gid, run = str(g.id), self._run(g)
        if run is not None and str(run["id"]) not in {str(x) for x in g.outcome_ids}:
            return self._reconcile(g, run)
        refs = [str(x) for x in [*g.child_ids, *g.depends_on]]
        a = assess(g, self.store.get_goals(g.namespace, refs), run, self.clock(), self._disputed(g))
        if g.status == GoalStatus.paused:
            return []
        want = GoalStatus.succeeded if a.complete else GoalStatus.blocked if a.hard else GoalStatus.active
        if want != g.status:
            if (g := self._save(g, status=want)) is None:
                return []
            out = [f"{gid}: {want.value}" + (f" ({'; '.join(a.reasons)})" if a.reasons else "")]
            if want == GoalStatus.succeeded:
                out += self._notify_goal(g, "all required child goals succeeded")
            return out
        if not a.ready:
            return []
        clash = sorted({busy[_norm(p)] for p in _paths(g, "produces") if _norm(p) in busy} - {gid})
        if clash:
            return []  # serialized: another goal's live run writes the same path; retried next pass
        return self._submit(g, busy)

    def _submit(self, g: Goal, busy: dict[str, str]) -> list[str]:
        from humanai.cognition import stimulus
        st, gid = g.step, str(g.id)
        grant = {"roots": st.roots, "allowlist": st.allowlist}
        steps = [{"act": "execute_authorized_task", "argv": st.argv, "cwd": st.cwd, "grant": grant,
                  "timeout": st.timeout_seconds, "reason": f"goal {gid}: {st.expected_output}"}]
        if st.check:
            steps.append({"act": "execute_authorized_task", "argv": st.check, "cwd": st.cwd, "grant": grant,
                          "timeout": st.timeout_seconds, "reason": f"goal {gid}: completion check"})
        due = g.due_at is not None and g.due_at <= self.clock()
        stim = stimulus(StimulusKind.commitment_due if due else StimulusKind.authorized_task, g.namespace, g.scope,
                        f"goal step: {g.description}", [gid])
        payload = {"steps": steps, "scopes": [g.scope.value], "goal_id": gid, "step_hash": step_hash(st),
                   "score": {"goal_alignment": 1.0, "expected_benefit": g.priority, "urgency": 1.0 if due else g.priority}}
        # stable per-run key: a crash between this submit and the goal write re-finds the same task (no duplicate)
        t, _ = self.ledger.submit(g.namespace, "background", stim, payload, dedup_key=f"goal:{gid}:run:{len(g.run_ids) + 1}",
                                  idempotent=st.idempotent, max_attempts=self.s.scheduler.max_attempts if st.idempotent else 1)
        if self._save(g, run_ids=[*g.run_ids, t["id"]], status=GoalStatus.active) is None:
            return []
        busy.update({_norm(p): gid for p in _paths(g, "produces")})
        return [f"{gid}: run {t['id']} queued"]

    def _reconcile(self, g: Goal, run: dict) -> list[str]:
        """Account for a run's outcome exactly once (its id joins outcome_ids)."""
        gid, st = str(g.id), TaskState(run["state"])
        done = {"outcome_ids": [*g.outcome_ids, uuid.UUID(run["id"])]}
        if st in LIVE:
            if run["payload"].get("step_hash") != step_hash(g.step) and st == TaskState.queued:
                self.cancel(run["id"])  # obsolete: the step was revised before it ran
                return [f"{gid}: obsolete run {run['id']} cancelled"] if self._save(g, **done) else []
            return []
        if st == TaskState.succeeded and run["payload"].get("step_hash") == step_hash(g.step):
            missing = [str(p) for p in _paths(g, "produces") if not p.exists()]
            status = GoalStatus.failed if missing else GoalStatus.succeeded
            why = f"expected output missing: {', '.join(missing)}" if missing else "step and checks passed"
        elif st == TaskState.succeeded:
            status, why = g.status, "an earlier step version finished; the revised step runs next"
        elif st == TaskState.failed:
            status, why = GoalStatus.failed, run["summary"]
        elif g.status in (GoalStatus.paused, GoalStatus.cancelled):
            status, why = g.status, f"run {st.value}"
        else:  # interrupted (uncertain) or cancelled outside the goal: never re-run blindly
            status, why = GoalStatus.blocked, f"run {st.value}: {run['summary']}"
        if self._save(g, status=status, **done) is None:
            return []
        out = [f"{gid}: run {run['id']} {st.value} -> {status.value} ({why})"]
        if status in (GoalStatus.succeeded, GoalStatus.failed):
            out += self._notify_goal(g, why, run)
        return out

    def _save(self, g: Goal, **upd) -> Goal | None:
        """Executive write through the capture door; a concurrent client write wins (retried next pass)."""
        from humanai.graph import VersionConflict
        new = g.model_copy(update={**upd, "updated_at": self.clock()})
        try:
            w = self.capture.commit_goal(new, g.version)
        except VersionConflict:
            return None
        return new.model_copy(update={"version": w.version})

    # ----- commitments -----

    def _commitments(self) -> list[MemoryRecord]:
        return self.store.active_commitments(self.s.goals.max_commitments_per_pass)

    def _condition(self, rec: MemoryRecord, now: datetime) -> str | None:
        if rec.valid_from is not None and rec.valid_from <= now:
            return "due"
        for tag in rec.tags:
            if tag.startswith(WHEN_GOAL):
                gid, _, want = tag.removeprefix(WHEN_GOAL).partition(":")
                g = self.store.get_goals(rec.namespace, [gid]).get(gid)
                if g is not None and g.status.value == want:
                    return f"goal {gid} is {want}"
        return None

    def _delivered_before(self, rec: MemoryRecord) -> bool:
        """An earlier wording of this commitment, with the same due time, was already delivered (once only)."""
        cur = rec
        while cur.revision.supersedes:
            prev = self.store.get_memory(rec.namespace, [rec.scope], str(cur.revision.supersedes[0]))
            if prev is None or prev.kind != rec.kind or prev.valid_from != rec.valid_from:
                return False
            t = self.ledger.find(f"commitment:{prev.id}")
            if t is not None and t["state"] != TaskState.queued.value:
                return True
            cur = prev
        return False

    def check_commitments(self) -> list[dict]:
        now, out = self.clock(), []
        for rec in self._commitments():
            if (why := self._condition(rec, now)) is not None and not self._delivered_before(rec):
                if (note := self._deliver(rec, why)) is not None:
                    out.append(note)
        return out

    def _deliver(self, rec: MemoryRecord, why: str) -> dict | None:
        from humanai.cognition import stimulus
        missed = rec.valid_from is not None and rec.valid_from < self.started_at
        label = "missed" if missed else "due"
        stim = stimulus(StimulusKind.commitment_due, rec.namespace, rec.scope, rec.content, [str(rec.id)])
        t, _ = self.ledger.submit(rec.namespace, "commitment", stim, {"memory_id": str(rec.id)},
                                  dedup_key=f"commitment:{rec.id}", idempotent=True,
                                  max_attempts=self.s.scheduler.max_attempts)
        if t["state"] != TaskState.queued.value or self.ledger.lease(t["id"], self.owner,
                                                                     self.s.scheduler.lease_seconds) is None:
            return None  # delivered already (or cancelled): once only
        note = {"id": t["id"], "kind": "commitment", "label": label, "memory_id": str(rec.id),
                "namespace": rec.namespace, "content": rec.content, "condition": why,
                "due_at": rec.valid_from.isoformat() if rec.valid_from else None, "delivered_at": self.clock().isoformat()}
        return self._emit(t["id"], note, f"Delivered commitment reminder ({label}, {why}): {rec.content}", rec.scope)

    def _notify_goal(self, g: Goal, why: str, run: dict | None = None) -> list[str]:
        """A goal with a due time (an authorized scheduled check) reports its outcome once; late if it came due
        before this process started (it was off or stopped)."""
        if g.due_at is None:
            return []
        from humanai.cognition import stimulus
        label = "late" if g.due_at < self.started_at else "on time"
        stim = stimulus(StimulusKind.commitment_due, g.namespace, g.scope, g.description, [str(g.id)])
        t, created = self.ledger.submit(g.namespace, "commitment", stim, {"goal_id": str(g.id)},
                                        dedup_key=f"goal-report:{g.id}:{len(g.run_ids)}", idempotent=True,
                                        max_attempts=self.s.scheduler.max_attempts)
        if t["state"] != TaskState.queued.value or self.ledger.lease(t["id"], self.owner,
                                                                     self.s.scheduler.lease_seconds) is None:
            return []
        note = {"id": t["id"], "kind": "goal", "label": label, "goal_id": str(g.id), "namespace": g.namespace,
                "content": f"{g.description}: {g.status.value} ({why})", "due_at": g.due_at.isoformat(),
                "run_id": run["id"] if run else None, "delivered_at": self.clock().isoformat()}
        self._emit(t["id"], note, f"Scheduled goal check reported ({label}): {note['content']}", g.scope)
        return [f"{g.id}: reported ({label})"]

    def _emit(self, task_id: str, note: dict, content: str, scope: Scope) -> dict | None:
        from humanai.cognition import receipt
        try:
            self._append_once(note)
        except OSError as e:  # not delivered: back to the queue, retried next pass (never silently dropped)
            self.ledger.requeue(task_id, self.owner, 0.0, f"notification not written: {e}", False)
            return None
        rc = receipt(ReceiptKind.message_delivery, f"notification {task_id}")
        publish = {"namespace": note["namespace"], "scope": scope.value, "content": content,
                   "source_actor": "assistant", "receipt_id": rc.id}
        self.ledger.complete(task_id, self.owner, TaskState.succeeded, f"notified ({note['label']})", receipt=rc,
                             publish=publish)
        self.notify(note)
        if self.controller is not None and self.controller.capture is not None:
            self.controller.publish(self.ledger.get(task_id))  # the delivery becomes an episode (idempotent)
        return note

    def _append_once(self, note: dict) -> None:
        f = self.layout.notifications_file
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists() and any(json.loads(line).get("id") == note["id"] for line in
                              f.read_text(encoding="utf-8").splitlines() if line.strip()):
            return  # written before a crash cut off the commit: not repeated
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(note) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def notifications(self) -> list[dict]:
        f = self.layout.notifications_file
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.exists() else []

    # ----- idle-shutdown hold and status -----

    def pending(self, horizon: timedelta) -> list[str]:
        """Undelivered commitments and scheduled goal checks due within `horizon` (or overdue)."""
        by = self.clock() + horizon
        out = []
        for r in self._commitments():
            if r.valid_from is not None and r.valid_from <= by:
                t = self.ledger.find(f"commitment:{r.id}")
                if (t is None or t["state"] == TaskState.queued.value) and not self._delivered_before(r):
                    out.append(f"commitment {r.id}")
        out += [f"goal {g.id}" for g in self.store.goals_by_status([GoalStatus.active.value], self.s.goals.max_goals_per_pass)
                if g.due_at is not None and g.due_at <= by and g.step is not None and not g.run_ids]
        return out

    def hold(self) -> str | None:
        p = self.pending(timedelta(minutes=self.s.lifecycle.idle_hold_horizon_minutes))
        return f"{len(p)} commitment(s) due within {self.s.lifecycle.idle_hold_horizon_minutes:g} min" if p else None

    def summary(self) -> dict:
        n = len(self.pending(timedelta(days=36500)))
        out = {"pending_commitments": n, "last_pass": self.last}
        if self.s.lifecycle.idle_shutdown_minutes > 0 and n:
            out["warning"] = (f"idle shutdown is on: {n} pending commitment(s) are delivered only while the stack is "
                              "up and may be delivered late (labeled missed)")
        return out


__all__ = ["Assessment", "GoalError", "GoalService", "assess", "find_cycle", "step_hash"]
