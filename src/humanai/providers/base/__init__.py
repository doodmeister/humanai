"""Provider adapter protocol (SPEC 9): capabilities, diagnosis, run specs/results, normalized events, the persisted
run + approval/input request store, and the delegation-depth guard.

Every service-owned provider run is headless: when the provider asks for approval or input, the run stops before
the action executes, the request is persisted here (SQLite, the ops database) and the task waits. Only an
authenticated human-facing surface (role `operator`: CLI, HTTP, UI) resolves it; expiry is a reject. A resumed run
gets exactly the decided action allowed or denied. Adapters never send anything themselves: their `transmit` is
reached only through the egress door (`humanai.cognition.egress.send`).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from humanai.contracts import (PendingRequest, Provider, ProviderEvent, ProviderEventType, RequestKind, RequestStatus,
                               RunState, Usage)

HUMAN_ROLE = "operator"  # only a profile with this role (CLI / HTTP / UI) may resolve a request
WORKER_ROLE = "worker"   # the profile a delegated worker's MCP bridge uses: memory yes, new orchestrator jobs no
DEPTH_ENV = "HUMANAI_DELEGATION_DEPTH"
PARENT_ENV = "HUMANAI_PARENT_RUN"
TERMINAL_RUN = (RunState.completed, RunState.failed, RunState.cancelled, RunState.interrupted)

SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_runs(id TEXT PRIMARY KEY, provider TEXT NOT NULL, kind TEXT NOT NULL, task_id TEXT,
  session_id TEXT, state TEXT NOT NULL, model TEXT, depth INTEGER NOT NULL, parent_run_id TEXT, resumed_session TEXT,
  started_at REAL NOT NULL, ended_at REAL, usage TEXT, error TEXT, meta TEXT);
CREATE INDEX IF NOT EXISTS provider_runs_task ON provider_runs(task_id);
CREATE TABLE IF NOT EXISTS provider_requests(id TEXT PRIMARY KEY, kind TEXT NOT NULL, action TEXT NOT NULL,
  target TEXT NOT NULL, run_id TEXT NOT NULL, task_id TEXT, session_id TEXT, action_key TEXT NOT NULL,
  tool_input TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, status TEXT NOT NULL,
  resolved_by TEXT, reason TEXT, consumed INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS provider_requests_status ON provider_requests(status, expires_at);
"""


class DelegationRefused(Exception):
    """Recursion guard: a delegated worker cannot start another orchestrator run beyond the depth cap."""


class RequestError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code  # SPEC 9 envelope code: not_found | scope_denied | invalid_argument


@dataclass(frozen=True)
class Capabilities:
    provider: str
    reasoning: bool
    execution: bool
    streaming: bool
    approvals: bool
    input_requests: bool
    cancellation: bool
    resume: bool
    usage: bool
    structured_output: bool
    limitations: tuple[str, ...] = ()


@dataclass
class Diagnosis:
    """Availability/auth from the provider's own documented diagnostics; `action` is the operator's next step."""
    provider: str
    available: bool
    exe: str | None = None
    version: str | None = None
    auth: dict = field(default_factory=dict)
    detail: str = ""
    action: str | None = None


@dataclass
class RunSpec:
    kind: str  # reasoning (no tools at all) | execution (granted tools/dirs; everything else needs approval)
    prompt: str
    cwd: str | None = None
    roots: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    model: str | None = None
    schema: dict | None = None
    timeout: float | None = None
    max_turns: int | None = None
    token_cap: int | None = None  # the run is stopped when its reported usage passes this (budget reservation)
    task_id: str | None = None
    namespace: str | None = None
    scopes: tuple[str, ...] = ()
    origin: str = "foreground"
    depth: int = 1
    parent_run_id: str | None = None
    resume: str | None = None  # provider session id to continue
    decisions: dict[str, tuple[bool, str]] = field(default_factory=dict)  # action_key -> (allow, message)
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class RunResult:
    run_id: str
    provider: str
    state: RunState
    session_id: str | None = None
    text: str = ""
    usage: Usage | None = None
    structured: object = None
    error: str | None = None
    request: PendingRequest | None = None
    events: list[ProviderEvent] = field(default_factory=list)
    meta: dict = field(default_factory=dict)


class Adapter(Protocol):
    provider: str
    capabilities: Capabilities

    def diagnose(self) -> Diagnosis: ...

    def bind(self, spec: RunSpec, cancel: threading.Event | None = None,
             stop_state: Callable[[], RunState] = lambda: RunState.cancelled): ...  # -> object with transmit()

    def shutdown(self) -> None: ...


def check_depth(spec: RunSpec, max_depth: int) -> None:
    if spec.depth > max_depth:
        raise DelegationRefused(f"delegation depth {spec.depth} exceeds the cap {max_depth}: a delegated worker "
                                "cannot start another orchestrator run")


def action_key(tool_name: str, tool_input: dict) -> str:
    """Identity of one action: the tool and its arguments. A shell tool's free-text `description` is not an
    argument (the model rewrites it when it retries), so it is not part of the identity."""
    args = {k: v for k, v in tool_input.items() if k != "description"}
    return hashlib.sha256(json.dumps([tool_name, args], sort_keys=True, default=str).encode()).hexdigest()


def _utc(t: float) -> datetime:
    return datetime.fromtimestamp(t, timezone.utc)


class Events:
    """Builds the normalized, sequenced event stream of one run; `sink` sees each event as it happens."""

    def __init__(self, provider: str, run_id: str, sink: Callable[[ProviderEvent], None] | None = None):
        self.provider, self.run_id, self.sink = Provider(provider), run_id, sink
        self.items: list[ProviderEvent] = []

    def emit(self, type: ProviderEventType, **kw) -> ProviderEvent:
        e = ProviderEvent(type=type, provider=self.provider, run_id=self.run_id, seq=len(self.items),
                          at=datetime.now(timezone.utc), **kw)
        self.items.append(e)
        if self.sink is not None:
            self.sink(e)
        return e


class Store:
    """Provider runs (external session ids, state, usage) and pending approval/input requests, in the ops SQLite
    database next to the ledger (backed up with it)."""

    def __init__(self, path: Path | str, clock: Callable[[], float] = time.time):
        self.clock = clock
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def _x(self, sql: str, *a) -> list[sqlite3.Row]:
        with self._lock:
            return self.db.execute(sql, a).fetchall()

    # ----- runs -----

    def start_run(self, spec: RunSpec, provider: str, model: str | None) -> None:
        self._x("INSERT INTO provider_runs(id,provider,kind,task_id,state,model,depth,parent_run_id,resumed_session,"
                "started_at) VALUES(?,?,?,?,?,?,?,?,?,?)", spec.run_id, provider, spec.kind, spec.task_id,
                RunState.starting.value, model, spec.depth, spec.parent_run_id, spec.resume, self.clock())

    def set_session(self, run_id: str, session_id: str) -> None:
        self._x("UPDATE provider_runs SET session_id=?, state=? WHERE id=? AND state=?", session_id,
                RunState.running.value, run_id, RunState.starting.value)

    def finish_run(self, r: RunResult) -> None:
        self._x("UPDATE provider_runs SET state=?, session_id=coalesce(?, session_id), ended_at=?, usage=?, error=?, "
                "meta=? WHERE id=?", r.state.value, r.session_id, self.clock(),
                r.usage.model_dump_json() if r.usage else None, r.error, json.dumps(r.meta, default=str), r.run_id)

    def run(self, run_id: str) -> dict | None:
        r = self._x("SELECT * FROM provider_runs WHERE id=?", run_id)
        return dict(r[0]) if r else None

    def runs(self, task_id: str | None = None, limit: int = 50) -> list[dict]:
        q = "SELECT * FROM provider_runs" + (" WHERE task_id=?" if task_id else "") + " ORDER BY started_at DESC LIMIT ?"
        return [dict(r) for r in self._x(q, *([task_id] if task_id else []), limit)]

    def reconcile(self) -> list[str]:
        """Runs left starting/running by a previous process (killed by `off` or a crash) are interrupted."""
        rows = self._x("SELECT id FROM provider_runs WHERE state IN (?,?)", RunState.starting.value,
                       RunState.running.value)
        self._x("UPDATE provider_runs SET state=?, ended_at=?, error=coalesce(error, ?) WHERE state IN (?,?)",
                RunState.interrupted.value, self.clock(), "the service stopped while the run was active",
                RunState.starting.value, RunState.running.value)
        return [r["id"] for r in rows]

    # ----- approval / input requests -----

    def add_request(self, kind: RequestKind, action: str, target: str, run_id: str, *, task_id: str | None,
                    session_id: str | None, key: str, tool_input: dict, expiry_seconds: float) -> PendingRequest:
        now = self.clock()
        req = PendingRequest(id=uuid.uuid4(), kind=kind, action=action, target=target or action,
                             requesting_run_id=run_id, created_at=_utc(now), expires_at=_utc(now + expiry_seconds),
                             status=RequestStatus.pending)
        self._x("INSERT INTO provider_requests(id,kind,action,target,run_id,task_id,session_id,action_key,tool_input,"
                "created_at,expires_at,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", str(req.id), kind.value, action,
                req.target, run_id, task_id, session_id, key, json.dumps(tool_input, default=str), now,
                now + expiry_seconds, RequestStatus.pending.value)
        return req

    @staticmethod
    def contract(r: dict) -> PendingRequest:
        return PendingRequest(id=r["id"], kind=r["kind"], action=r["action"], target=r["target"],
                              requesting_run_id=r["run_id"], created_at=_utc(r["created_at"]),
                              expires_at=_utc(r["expires_at"]), status=r["status"], resolved_by=r["resolved_by"],
                              reason=r["reason"])

    def request(self, request_id: str) -> dict | None:
        r = self._x("SELECT * FROM provider_requests WHERE id=?", str(request_id))
        return dict(r[0]) if r else None

    def pending(self, task_id: str | None = None) -> list[dict]:
        q = "SELECT * FROM provider_requests WHERE status='pending'" + (" AND task_id=?" if task_id else "")
        return [dict(r) for r in self._x(q + " ORDER BY created_at", *([task_id] if task_id else []))]

    def resolve(self, request_id: str, approve: bool, *, by: str, roles: list[str], reason: str | None = None) -> dict:
        """Human decision. A caller without the operator role (an MCP companion or a worker) can never resolve a
        request, its own included. An expired request is a reject and cannot be approved late."""
        if HUMAN_ROLE not in roles:
            raise RequestError("scope_denied", "only an authenticated human-facing surface (operator role) can "
                                               "approve or reject a request")
        with self._lock:
            r = self.request(request_id)
            if r is None:
                raise RequestError("not_found", "no such request")
            if r["status"] == RequestStatus.pending.value and r["expires_at"] <= self.clock():
                self._expire([r["id"]])
                r = self.request(request_id)
            if r["status"] != RequestStatus.pending.value:
                raise RequestError("invalid_argument", f"request is already {r['status']}")
            st = RequestStatus.approved if approve else RequestStatus.rejected
            self._x("UPDATE provider_requests SET status=?, resolved_by=?, reason=? WHERE id=? AND status='pending'",
                    st.value, by, reason, r["id"])
            return self.request(request_id)

    def _expire(self, ids: list[str]) -> None:
        for i in ids:
            self._x("UPDATE provider_requests SET status=?, resolved_by='expiry', reason=coalesce(reason, ?) "
                    "WHERE id=? AND status='pending'", RequestStatus.expired.value,
                    "no human decision before expiry (treated as reject)", i)

    def expire_due(self) -> list[dict]:
        with self._lock:
            due = [dict(r) for r in self._x("SELECT * FROM provider_requests WHERE status='pending' AND expires_at<=?",
                                            self.clock())]
            self._expire([r["id"] for r in due])
        return [self.request(r["id"]) for r in due]

    def close_for_task(self, task_id: str, reason: str) -> int:
        rows = self.pending(task_id)
        for r in rows:
            self._x("UPDATE provider_requests SET status=?, resolved_by='cancel', reason=? WHERE id=? AND "
                    "status='pending'", RequestStatus.rejected.value, reason, r["id"])
        return len(rows)

    def decision(self, task_id: str) -> dict | None:
        """The latest resolved, not yet used decision for a task (what the resumed step acts on)."""
        r = self._x("SELECT * FROM provider_requests WHERE task_id=? AND status<>'pending' AND consumed=0 "
                    "ORDER BY created_at DESC LIMIT 1", task_id)
        return dict(r[0]) if r else None

    def consume(self, request_id: str) -> None:
        self._x("UPDATE provider_requests SET consumed=1 WHERE id=?", str(request_id))
