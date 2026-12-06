"""Scheduler (SPEC 7.5, 3.3): foreground cycles on demand, at most one bounded background cycle at a time.

The periodic eligibility check is an in-process comparison (no model inference) and never counts as activity
for idle shutdown. Foreground requests (and pause) preempt background work: the background cycle yields at its
next act boundary and its task returns to the queue without consuming an attempt. Nothing is scheduled while paused,
stopped or off, and `stop()` ends every worker (running cycles are cancelled; anything cut off is reconciled
on the next start).
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from types import SimpleNamespace

from humanai.contracts import StimulusKind, TaskState
from humanai.ledger import Ledger
from humanai.settings import Settings


class Scheduler:
    def __init__(self, s: Settings, ledger: Ledger, controller, *, hold_reason: Callable[[], str | None],
                 selfstate=None, clock: Callable[[], float] = time.monotonic):
        self.s, self.ledger, self.controller, self.selfstate = s, ledger, controller, selfstate
        self.hold_reason, self.clock = hold_reason, clock  # hold_reason: paused / stopped / off, else None
        self.owner = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"  # lease owner: this daemon process only
        self.preempt = threading.Event()  # set while any foreground cycle runs
        self._fg = 0
        self._fg_gen = 0  # foreground cycles started so far: a background cycle yields if this moved
        self._lock = threading.Lock()
        self._bg: threading.Thread | None = None
        self._fg_threads: set[threading.Thread] = set()
        self._next_check = 0.0
        self.stopping = False
        self.last_check: dict = {}
        self.reflection = None  # WP-16 ReflectionService: idle units when nothing else is queued

    # ----- startup reconciliation (SPEC 4, 7.5, scenario 12) -----

    def startup(self) -> dict:
        rec = self.ledger.reconcile_after_restart(self.owner)
        pubs = self.controller.publish_pending() if self.controller.capture is not None else []
        return {"reconciled": rec, "published": pubs}

    # ----- foreground -----

    @contextmanager
    def _foreground(self):
        with self._lock:
            self._fg += 1
            self._fg_gen += 1
            self.preempt.set()
        try:
            yield
        finally:
            with self._lock:
                self._fg -= 1
                if self._fg == 0 and not self.stopping:
                    self.preempt.clear()

    def submit(self, namespace: str, stim: dict, payload: dict, *, origin: str = "foreground",
               dedup_key: str | None = None, idempotent: bool = True) -> tuple[dict, bool]:
        return self.ledger.submit(namespace, origin, stim, payload, dedup_key=dedup_key, idempotent=idempotent,
                                  max_attempts=self.s.scheduler.max_attempts)

    def run_foreground(self, task_id: str, wait: float | None = None) -> dict:
        """Run a foreground task now (background work yields) and wait up to `wait` seconds for it."""
        if self.stopping:
            raise RuntimeError("daemon is shutting down; task left queued")

        def work():
            with self._foreground():
                t = self.ledger.lease(task_id, self.owner, self.s.scheduler.lease_seconds)
                if t is not None:
                    self.controller.run(t, self.owner)
            self._fg_threads.discard(threading.current_thread())

        th = threading.Thread(target=work, name=f"fg-{task_id[:8]}", daemon=True)
        self._fg_threads.add(th)
        th.start()
        th.join(self.s.scheduler.request_wait_seconds if wait is None else wait)
        return self.ledger.get(task_id)

    def cancel(self, task_id: str) -> TaskState | None:
        st = self.ledger.request_cancel(task_id)
        self.controller.cancel(task_id)  # a running tool is killed now, not at the next boundary
        return st

    # ----- background -----

    def _model_gate(self, t: dict) -> str | None:
        if not t["payload"].get("requires_model"):
            return None
        if t["payload"].get("operator_requested"):  # WP-20, decisions #46: the operator asked; not autonomous work
            if self.controller.reasoner is None:
                return "no provider is enabled for service-owned model calls ([providers] enabled)"
            if self.s.egress.no_egress:
                return "no_egress is on: nothing may leave the machine"
            return None
        if not self.s.egress.autonomous_model_calls or self.controller.reasoner is None:
            return "autonomous model calls are disabled until a provider is explicitly enabled"
        last = self.ledger.last_egress("background")
        if last is not None and self.ledger.clock() - last < self.s.scheduler.model_cycle_interval_minutes * 60:
            return f"one model-assisted background cycle per {self.s.scheduler.model_cycle_interval_minutes:g} min"
        return None

    def tick(self, force: bool = False) -> dict | None:
        """Cheap eligibility check; starts at most one bounded background cycle. Called by the daemon loop."""
        now = self.clock()
        if not force and now < self._next_check:
            return None
        self._next_check = now + self.s.scheduler.eligibility_check_seconds
        out = self._check()
        self.last_check = {"at": time.time(), **out}
        return out

    def _check(self) -> dict:
        if self.stopping:
            return {"started": None, "why": "stopping"}
        if why := self.hold_reason():
            return {"started": None, "why": why}
        if self.ledger.counts()["publication_pending"] and self.controller.capture is not None:
            self.controller.publish_pending()  # local maintenance: finish publications left pending
        if self._bg is not None and self._bg.is_alive():
            return {"started": None, "why": "a background cycle is running (max 1)"}
        if self.preempt.is_set():
            return {"started": None, "why": "foreground work active"}
        cands = self.ledger.queued("background")
        if not cands and self.reflection is not None:  # WP-16 idle: choose at most one bounded unit (no model here)
            e = self.s.egress
            self.reflection.idle(e.autonomous_model_calls and not e.no_egress and self.controller.reasoner is not None)
            cands = self.ledger.queued("background")
        if not cands:
            return {"started": None, "why": "no eligible background task"}
        from humanai.selfstate import Candidate, rank
        ws = self.selfstate.state if self.selfstate is not None else None
        gates = {t["id"]: self._model_gate(t) for t in cands}
        by_id = {t["id"]: t for t in cands}
        cs = [Candidate(id=t["id"], description=t["stimulus"]["content"][:80], authorized=gates[t["id"]] is None,
                        due_commitment=t["stimulus"]["kind"] == StimulusKind.commitment_due.value,
                        **{k: v for k, v in (t["payload"].get("score") or {}).items() if k in Candidate.model_fields})
              for t in cands]
        ranked = rank(cs, ws, self.s.selfstate) if ws is not None else []
        pick = next((r for r in ranked if r.eligible), None)
        if pick is None:
            return {"started": None, "why": "; ".join(f"{r.candidate_id[:8]}: {gates[r.candidate_id] or r.gate}"
                                                     for r in ranked) or "no working self"}
        sel = {"total": pick.total, "contributions": pick.contributions, "policy_version": pick.policy_version}
        t = self.ledger.lease(pick.candidate_id, self.owner, self.s.scheduler.lease_seconds, selection=sel)
        if t is None:
            return {"started": None, "why": "task was taken or cancelled"}
        gen = self._fg_gen  # sticky: a foreground request shorter than one act still makes the cycle yield
        yield_ = SimpleNamespace(is_set=lambda: self._fg_gen != gen or self.preempt.is_set()
                                 or self.hold_reason() is not None)
        self._bg = threading.Thread(target=self.controller.run, args=(t, self.owner, yield_),
                                    name=f"bg-{t['id'][:8]}", daemon=True)
        self._bg.start()
        return {"started": t["id"], "selection": sel, "description": by_id[t["id"]]["stimulus"]["content"][:80]}

    # ----- stop and holds -----

    def stop(self, deadline: float) -> list[str]:
        """Stop scheduling, cancel running cycles, wait (bounded) for workers. Returns workers still alive."""
        self.stopping = True
        self.preempt.set()
        self.controller.shutdown()  # running tools are killed; cycles end as `interrupted`
        left = []
        for th in [self._bg, *list(self._fg_threads)]:
            if th is not None:
                th.join(max(0.0, deadline - self.clock()))
                if th.is_alive():
                    left.append(th.name)
        return left

    def holds(self) -> dict[str, Callable[[], str | None]]:
        """Idle-shutdown holds (SPEC 3.3), registered in `Daemon.holds`."""
        def tasks() -> str | None:
            c = self.ledger.counts()
            parts = [f"{c[k]} {k}" for k in ("leased", "running", "waiting_for_approval", "waiting_for_input")
                     if c.get(k)]
            runnable = len(self.ledger.queued("foreground")) + sum(
                1 for t in self.ledger.queued("background")
                if self._model_gate(t) is None and not t["payload"].get("idle_unit"))  # reflection never holds the stack
            if runnable:  # a task gated off (e.g. model calls disabled) cannot run, so it does not hold the stack up
                parts.append(f"{runnable} queued")
            if c["publication_pending"]:
                parts.append(f"{c['publication_pending']} publication pending")
            return ", ".join(parts) or None

        def batch() -> str | None:
            return "background cycle running" if self._bg is not None and self._bg.is_alive() else None
        return {"ledger tasks": tasks, "maintenance batch": batch}

    def status(self) -> dict:
        return {"owner": self.owner, "counts": self.ledger.counts(), "last_check": self.last_check,
                "background_running": bool(self._bg and self._bg.is_alive()), "foreground_active": self._fg,
                "reasoner": None if self.controller.reasoner is None else
                f"{self.controller.reasoner.provider}/{self.controller.reasoner.model}",
                "no_egress": self.s.egress.no_egress, "autonomous_model_calls": self.s.egress.autonomous_model_calls}
