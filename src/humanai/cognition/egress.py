"""THE external egress door (SPEC 3.2) and the per-cycle budget (SPEC 7.5).

Every send of content to a provider or other external model goes through `send()`: it enforces `no_egress`,
reserves budget before the call, records what was sent (provider, model, memory/source ids, token count,
purpose) and reconciles actual usage afterwards (unknown usage keeps the full reservation). Provider adapters
(WP-13+) implement `Reasoner.transmit`; nothing but this module may call it (guard test in tests/cognition).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

from humanai.contracts import Usage
from humanai.ledger import Ledger
from humanai.settings import Settings


class EgressRefused(Exception):
    """`no_egress` is on: nothing left the machine."""


class BudgetExceeded(Exception):
    def __init__(self, what: str):
        super().__init__(f"budget exceeded: {what}")
        self.what = what


class ProviderFailed(Exception):
    """The provider run ended without a usable result (failed, interrupted, cancelled); detail in the message."""


@dataclass
class Reply:
    text: str
    usage: Usage | None = None  # None = the provider did not report usage
    run: object = None  # the adapter's RunResult (session id, state, events), when the reasoner is a provider run


class Reasoner(Protocol):
    provider: str
    model: str

    def transmit(self, prompt: str, *, max_tokens: int, schema: dict | None = None) -> Reply: ...


@dataclass
class Budget:
    """One cycle's caps (SPEC 7.5): model calls, tool actions, wall clock, tokens; background cycles also draw on
    the rolling-day background token cap. Every check happens BEFORE the work it guards."""
    s: Settings
    ledger: Ledger
    task_id: str | None
    origin: str  # foreground | background
    clock: object = time.monotonic
    max_tokens: int | None = None
    max_seconds: float | None = None
    calls: int = 0
    tools: int = 0
    tokens: int = 0
    started: float = field(default=0.0)

    def __post_init__(self):
        b = self.s.budget
        tok, sec = (b.cycle_tokens, b.cycle_seconds) if self.origin == "background" else             (b.foreground_cycle_tokens, b.foreground_cycle_seconds)  # SPEC 7.5's defaults are the background caps
        self.max_tokens = min(self.max_tokens or tok, tok)
        self.max_seconds = min(self.max_seconds or sec, sec)
        self.started = self.clock()

    def elapsed(self) -> float:
        return self.clock() - self.started

    def check_time(self) -> None:
        if self.elapsed() >= self.max_seconds:
            raise BudgetExceeded(f"wall clock {self.elapsed():.1f}s >= {self.max_seconds:g}s")

    def remaining_seconds(self) -> float:
        return max(0.0, self.max_seconds - self.elapsed())

    def take_tool(self) -> None:
        self.check_time()
        if self.tools >= self.s.budget.max_tool_actions:
            raise BudgetExceeded(f"tool actions {self.tools} >= {self.s.budget.max_tool_actions} per cycle")
        self.tools += 1

    def reserve(self, tokens: int, purpose: str) -> str:
        self.check_time()
        b = self.s.budget
        if self.calls >= b.max_model_calls:
            raise BudgetExceeded(f"model calls {self.calls} >= {b.max_model_calls} per cycle")
        if self.tokens + tokens > self.max_tokens:
            raise BudgetExceeded(f"cycle tokens {self.tokens} + {tokens} > {self.max_tokens}")
        if self.origin == "background":
            used = self.ledger.tokens_used("background")
            if used + tokens > b.daily_background_tokens:
                raise BudgetExceeded(f"background tokens today {used} + {tokens} > {b.daily_background_tokens}")
        self.calls += 1
        self.tokens += tokens
        return self.ledger.reserve(self.task_id, self.origin, purpose, tokens)

    def settle(self, rid: str, reserved: int, actual: int | None) -> None:
        if actual is not None:
            self.tokens += actual - reserved
        self.ledger.settle(rid, actual)

    def used(self) -> dict:
        return {"model_calls": self.calls, "tool_actions": self.tools, "tokens": self.tokens,
                "seconds": round(self.elapsed(), 3)}


def estimate_tokens(s: Settings, text: str) -> int:
    return int(len(text) / s.budget.chars_per_token) + 1


def send(reasoner: Reasoner, prompt: str, *, s: Settings, budget: Budget, purpose: str,
         memory_ids: list[str] = (), source_ids: list[str] = (), max_tokens: int | None = None,
         schema: dict | None = None) -> Reply:
    """THE egress door. Raises EgressRefused (no_egress) or BudgetExceeded before anything is sent."""
    max_tokens = max_tokens or s.cognition.response_max_tokens
    est = estimate_tokens(s, prompt) + max_tokens
    audit = dict(task_id=budget.task_id, origin=budget.origin, provider=reasoner.provider, model=reasoner.model,
                 purpose=purpose, memory_ids=list(memory_ids), source_ids=list(source_ids), tokens=est)
    if s.egress.no_egress:
        budget.ledger.audit_egress(**audit, outcome="refused: no_egress")
        raise EgressRefused(f"no_egress is on: {purpose} was not sent to {reasoner.provider}; nothing left the machine")
    try:
        rid = budget.reserve(est, purpose)
    except BudgetExceeded as e:
        budget.ledger.audit_egress(**audit, outcome=f"refused: {e}")
        raise
    budget.ledger.audit_egress(**audit, outcome="sent")
    try:
        reply = reasoner.transmit(prompt, max_tokens=max_tokens, schema=schema)
    except BaseException:
        budget.settle(rid, est, None)  # unknown usage: keep the full reservation
        raise
    u = reply.usage
    budget.settle(rid, est, u.input_tokens + u.output_tokens if u else None)
    return reply
