"""Loopback HTTP/SSE API of the daemon (SPEC 3, 9). Every route is authenticated.

Principals: a client profile (bearer token from `config/tokens/`), or the daemon's control token
(from the user-only `run/daemon.json`), which may only read status and request shutdown.
Errors always use the SPEC 9 envelope.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from humanai.auth import ScopeDenied, narrow
from humanai.contracts import (MAX_QUESTIONS, MCP_TOOLS, ClientProfile, CognitionCancelOut, CognitionRequestIn, CognitionRequestOut,
                               CognitionStatusOut, ErrorEnvelope, ExperienceRecordOut, MemoryCorrectOut, MemoryGetOut, MemorySearchOut,
                               GoalStatusOut, GoalUpsertOut, OutcomeRecordOut, Question, Scope, SearchHit, SearchMode)
from humanai.lifecycle.state import update_state

log = logging.getLogger(__name__)
CONTROL = "control"
STATUS_CODES = {"unauthenticated": 401, "scope_denied": 403, "not_found": 404, "invalid_argument": 422,
                "version_conflict": 409, "unavailable": 503, "degraded": 503, "budget_exceeded": 429, "disabled": 503}


class ApiError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.retryable, self.details = code, message, retryable, details or {}


def envelope(code: str, message: str, retryable: bool = False, details: dict | None = None) -> JSONResponse:
    body = ErrorEnvelope.model_validate({"error": {"code": code, "message": message, "retryable": retryable,
                                                   "details": details or {}}})
    return JSONResponse(body.model_dump(mode="json"), status_code=STATUS_CODES[code])


def _map(e: Exception) -> ApiError:
    from humanai.embedding import EmbeddingUnavailable
    from humanai.graph import GraphUnavailable, InvalidWrite, NotFound, VersionConflict
    from humanai.vector import VectorUnavailable
    if isinstance(e, ApiError):
        return e
    if isinstance(e, VersionConflict):
        return ApiError("version_conflict", str(e), False, {"current_version": e.current_version})
    from humanai.graph import Protected
    if isinstance(e, NotFound):
        return ApiError("not_found", "no such record in this client's scope")
    from humanai.capture import SubmissionConflict
    from humanai.graph import SourceUnavailable
    if isinstance(e, SubmissionConflict):
        return ApiError("invalid_argument", str(e), False, {"idempotency_key_reused": True})
    if isinstance(e, SourceUnavailable):
        return ApiError("invalid_argument", str(e), False, {"source_unavailable": True})
    if isinstance(e, Protected):
        return ApiError("invalid_argument", str(e), False, {"protected": e.rules})
    if isinstance(e, ScopeDenied):
        return ApiError("scope_denied", str(e))
    if isinstance(e, GraphUnavailable):
        return ApiError("unavailable", f"canonical store unavailable: {e}; nothing was written", True,
                        {"component": "neo4j"})
    if isinstance(e, (EmbeddingUnavailable, VectorUnavailable)):
        return ApiError("degraded", str(e), True, {"missing_capability": "semantic_search"})
    if isinstance(e, ValueError) and getattr(e, "details", None):  # diagnosed (e.g. goals.GoalError)
        return ApiError("invalid_argument", str(e), False, e.details)
    if isinstance(e, (ValidationError, InvalidWrite, ValueError)):
        return ApiError("invalid_argument", str(e))
    return ApiError("unavailable", f"internal error: {type(e).__name__}: {e}", True)


class ShutdownIn(BaseModel):
    reason: str = "stop"


class ChatIn(BaseModel):
    message: str
    scope: Scope | None = None


class DeleteIn(BaseModel):
    memory_id: str
    idempotency_key: str | None = None


class PinIn(BaseModel):
    memory_id: str
    expected_version: int
    pinned: bool = True


class QuestionsIn(BaseModel):
    memory_id: str
    expected_version: int
    questions: list[Question] = Field(max_length=MAX_QUESTIONS)


class UnarchiveIn(BaseModel):
    memory_id: str
    expected_version: int


class DecisionIn(BaseModel):
    reason: str | None = None  # a rejection reason, or the answer to an input request


class ImportIn(BaseModel):
    document: dict  # the export document itself: the daemon never opens a path on a client's behalf
    namespace: str | None = None  # target namespace (default: the profile's)
    dry_run: bool = True


class ExtractIn(BaseModel):
    text: str  # the note itself: the daemon never opens a path on a client's behalf
    scope: Scope | None = None
    source_type: str = "excerpt"  # excerpt | user-note
    idempotency_key: str | None = None  # default: derived from source type, scope and text


class EntityMergeIn(BaseModel):
    alias: str  # the name merged into `canonical`
    canonical: str
    scope: Scope | None = None
    apply: bool = False  # False: a dry run that writes nothing
    reason: str | None = None
    idempotency_key: str | None = None  # a retried apply with the same key returns the original merge


class EntityUnmergeIn(BaseModel):
    alias_id: str
    apply: bool = False


class RetentionIn(BaseModel):
    action: str = "status"  # status | dry_run | run (a whole run, batch by batch) | archived (list)
    limit: int | None = None
    namespace_only: bool = False  # dry_run: only this client's namespace
    days_ahead: float = Field(default=0, ge=0, le=36500)  # dry_run: forecast for a later day


def create_app(d, ready_t0: float | None = None) -> FastAPI:
    s = d.s

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        d.loop = asyncio.get_running_loop()
        task = asyncio.create_task(d.background_loop())
        if ready_t0 is not None:
            d.cold_start["daemon_ready_seconds"] = round(time.monotonic() - ready_t0, 2)
        try:
            yield
        finally:
            if d.exit_reason is None:
                d.exit_reason = "signal"
            task.cancel()
            deadline = d.clock() + s.daemon.drain_timeout_seconds
            await asyncio.to_thread(d.finish, deadline)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(ApiError)
    async def _api_error(_req, e: ApiError):
        return envelope(e.code, e.message, e.retryable, e.details)

    @app.exception_handler(RequestValidationError)
    async def _bad_request(_req, e: RequestValidationError):
        return envelope("invalid_argument", str(e.errors()))

    def principal(req: Request) -> ClientProfile | str:
        h = req.headers.get("authorization", "")
        token = h[7:] if h.lower().startswith("bearer ") else None
        if token and _eq(token, d.control_token):
            return CONTROL
        p = d.profiles.authenticate(token)
        if p is None:
            raise ApiError("unauthenticated", "missing, unknown or revoked token")
        return p

    def profile(req: Request, role: str | None = None, activity: bool = True) -> ClientProfile:
        p = principal(req)
        if p == CONTROL:
            raise ApiError("scope_denied", "the control token may only read status or request shutdown")
        if role and role not in p.roles:
            raise ApiError("scope_denied", f"requires role {role!r}")
        if activity:
            d.idle.touch()  # an authenticated client request or foreground turn (not status/health)
        return p

    async def call(kind: str, fn, *a):
        """Run blocking service code in a worker thread, tracked so drain sees it until it really ends."""
        def tracked():
            with d.work.track(kind):
                return fn(*a)
        try:
            return await asyncio.to_thread(tracked)
        except Exception as e:
            err = _map(e)
            if err.code in ("unavailable", "degraded"):  # our failure, not the caller's mistake
                log.exception("request %s failed", kind)
            raise err from e

    # ----- status / control -----

    @app.get("/v1/status")
    async def status(req: Request):
        principal(req)  # status never counts as activity
        return await asyncio.to_thread(d.status)

    @app.get("/v1/health/vector")
    async def vector_health(req: Request):
        principal(req)

        def _probe():
            v = d.embedder.embed(["doctor embedding probe"], query=True)
            norm = float((v ** 2).sum())
            h = d.index.health()
            return {"embedding_version": d.embedder.version, "dim": d.embedder.dim,
                    "embedding_ok": v.shape == (1, d.embedder.dim) and abs(norm - 1) <= 1e-4,
                    "embedding_detail": f"shape {v.shape}, norm^2 {norm:.4f}", "healthy": h.healthy,
                    "detail": h.detail, "generation": h.generation, "mode": h.mode,
                    "fragments": h.extra.get("fragments")}
        return await asyncio.to_thread(_probe)

    @app.post("/v1/shutdown")
    async def shutdown(req: Request, body: ShutdownIn):
        if principal(req) != CONTROL:
            raise ApiError("scope_denied", "shutdown is a lifecycle operation (stop/off)")
        d.request_exit(body.reason)
        return {"ok": True, "reason": d.exit_reason}

    @app.post("/v1/pause")
    async def pause(req: Request):
        profile(req, "operator")
        update_state(d.layout, paused=True)
        d.publish({"type": "paused", "paused": True})
        return {"paused": True, "note": "scheduled cognition paused; memory keeps serving"}

    @app.post("/v1/resume")
    async def resume(req: Request):
        profile(req, "operator")
        update_state(d.layout, paused=False)
        d.publish({"type": "paused", "paused": False})
        return {"paused": False}

    @app.post("/v1/reindex")
    async def reindex(req: Request):
        profile(req, "operator")
        from humanai.vector import reindex as _reindex
        lines: list[str] = []
        gen = await call("reindex", lambda: _reindex(s, d.layout, d.graph, d.embedder, say=lines.append))
        d.swap_index(gen)
        return {"generation": gen, "log": lines}

    @app.post("/v1/chat")
    async def chat(req: Request, body: ChatIn):
        p = profile(req)
        if getattr(d.controller, "reasoner", None) is None:  # no provider enabled: context only, never a made-up reply
            pkt = await call("chat", lambda: _context(d, p, body.message, body.scope, None))
            return {"reply": None, "context": pkt.model_dump(mode="json"),
                    "degraded": pkt.degraded + ["reasoner: no provider enabled ([providers] enabled); "
                                                "context retrieved, no reply generated"]}
        inp = CognitionRequestIn(objective=body.message, scope=body.scope)  # the same turn as the UI's chat
        out = await call("chat", lambda: t_cognition_request(d, p, inp, wait=s.daemon.chat_wait_seconds))
        t = d.ledger.get(str(out.task_id))
        done = t["state"] == "succeeded"
        return {"reply": t["summary"] if done else None, "task_id": t["id"], "state": t["state"],
                "degraded": [] if done else [f"no reply: task {t['state']}: {t['summary'] or ''}".strip()
                                            + f"; follow it with cognition_status task_id {t['id']}"]}

    @app.post("/v1/memory/delete")
    async def delete(req: Request, body: DeleteIn):
        p = profile(req, "operator")

        def _do():
            if d.graph.get_memory(p.namespace, p.allowed_scopes, body.memory_id) is None:
                raise ApiError("not_found", "no such record in this client's scope")
            ack = d.capture.delete(p.namespace, body.memory_id, f"{p.namespace}:{body.idempotency_key or body.memory_id}")
            d.publish({"type": "memory", "op": "delete", "id": body.memory_id})
            return {"memory_id": body.memory_id, "deleted": ack.committed, "indexing_status": ack.indexing.value,
                    "detail": ack.detail}
        return await call("delete", _do)

    @app.post("/v1/memory/pin")
    async def pin(req: Request, body: PinIn):
        p = profile(req, "operator")

        def _do():
            ack = d.capture.pin(p.namespace, p.allowed_scopes, body.memory_id, body.pinned, body.expected_version,
                                f"{p.namespace}:{body.memory_id}:{body.expected_version}:{body.pinned}")
            return {"memory_id": body.memory_id, "pinned": body.pinned, "record_version": ack.version,
                    "committed": ack.committed, "resolution": ack.resolution}
        return await call("pin", _do)

    @app.get("/v1/memory/questions")
    async def missing_questions(req: Request, limit: int = 50):
        """Memories in recall without a saved question (WP-36)."""
        p = profile(req, "operator")

        def _do():
            return {"memories": [{"memory_id": str(r.id), "record_version": r.record_version, "content": r.content}
                                 for r in d.capture.without_questions(p.namespace, p.allowed_scopes, max(1, limit))]}
        return await call("missing_questions", _do)

    @app.post("/v1/memory/questions")
    async def set_questions(req: Request, body: QuestionsIn):
        p = profile(req, "operator")

        def _do():
            key = hashlib.sha256("\n".join(body.questions).encode()).hexdigest()[:32]
            ack = d.capture.set_questions(p.namespace, p.allowed_scopes, body.memory_id, body.questions,
                                          body.expected_version,
                                          f"{p.namespace}:{body.memory_id}:{body.expected_version}:{key}")
            d.publish({"type": "memory", "op": "questions", "id": body.memory_id})
            return {"memory_id": body.memory_id, "record_version": ack.version, "questions": body.questions,
                    "resolution": ack.resolution, "indexing_status": ack.indexing.value}
        return await call("set_questions", _do)

    @app.post("/v1/memory/unarchive")
    async def unarchive(req: Request, body: UnarchiveIn):
        p = profile(req, "operator")

        def _do():
            ack = d.capture.unarchive(p.namespace, p.allowed_scopes, body.memory_id, body.expected_version,
                                      f"{p.namespace}:{body.memory_id}:{body.expected_version}")
            d.publish({"type": "memory", "op": "unarchive", "id": body.memory_id})
            return {"memory_id": body.memory_id, "record_version": ack.version, "committed": ack.committed,
                    "resolution": ack.resolution, "indexing_status": ack.indexing.value}
        return await call("unarchive", _do)

    @app.get("/v1/requests")
    async def requests(req: Request):
        """Pending provider approval/input requests (SPEC 9 headless approvals); human-facing (operator) only."""
        p = profile(req, "operator")
        rows = [r for r in d.provider_store.pending() if _task_ns(d, r) == p.namespace]
        return {"pending": [{**d.provider_store.contract(r).model_dump(mode="json"), "task_id": r["task_id"],
                             "tool_input": json.loads(r["tool_input"])} for r in rows]}

    @app.post("/v1/requests/{request_id}/{decision}")
    async def decide(req: Request, request_id: str, decision: str, body: DecisionIn | None = None):
        """Approve or reject. Only an authenticated human-facing profile (operator role) may decide; an MCP caller
        or a delegated worker never can, its own request included. The waiting task then resumes."""
        from humanai.providers.base import RequestError
        if decision not in ("approve", "reject"):
            raise ApiError("not_found", "use approve or reject")
        p = profile(req, "operator")
        r = d.provider_store.request(request_id)
        if r is None or _task_ns(d, r) != p.namespace:
            raise ApiError("not_found", "no such request")
        try:
            out = d.provider_store.resolve(request_id, decision == "approve", by=f"{p.client_kind.value}:{p.profile_id}",
                                           roles=p.roles, reason=body.reason if body else None)
        except RequestError as e:
            raise ApiError(e.code, str(e))
        resumed = await asyncio.to_thread(d.resume_task, r["task_id"]) if r["task_id"] else False
        return {"request": d.provider_store.contract(out).model_dump(mode="json"), "task_id": r["task_id"],
                "task_resumed": resumed}

    # ----- reviewable extraction (WP-20): operator only; a user-note is the operator's own note -----

    def _extract_status(p, event_id: str) -> dict:
        return d.extraction.status(p.namespace, p.allowed_scopes, event_id, gate=d.scheduler._model_gate)

    @app.post("/v1/extract")
    async def extract_submit(req: Request, body: ExtractIn):
        p = profile(req, "operator")
        scope = narrow(p, body.scope)[0] if body.scope else (Scope.project if Scope.project in p.allowed_scopes
                                                              else p.allowed_scopes[0])
        key = body.idempotency_key or "sha256:" + hashlib.sha256(
            f"{body.source_type}|{scope.value}|{body.text}".encode()).hexdigest()

        def _do():
            r = d.extraction.submit(p.namespace, scope, body.text, body.source_type, key)
            st = _extract_status(p, r["event_id"])
            return {**r, "state": st["state"], "reason": st["reason"], "idempotency_key": key}
        return await call("extract", _do)

    @app.get("/v1/extract/{event_id}")
    async def extract_status(req: Request, event_id: str):
        p = profile(req, "operator")
        return await call("extract", lambda: _extract_status(p, event_id))

    @app.post("/v1/extract/{event_id}/{candidate_id}/{decision}")
    async def extract_review(req: Request, event_id: str, candidate_id: str, decision: str,
                             resolve: str | None = None):
        """`resolve` (accept only, WP-23): change | correction, the reviewer's choice to supersede a conflict."""
        if decision not in ("accept", "reject"):
            raise ApiError("not_found", "use accept or reject")
        if resolve and decision != "accept":
            raise ApiError("invalid_argument", "resolve applies to accept only")
        p = profile(req, "operator")
        if decision == "accept":
            def fn(*a): return d.extraction.accept(*a, resolve=resolve)
        else:
            fn = d.extraction.reject
        out = await call("extract", lambda: fn(p.namespace, p.allowed_scopes, event_id, candidate_id))
        if out.get("committed") and not out.get("replayed"):
            d.publish({"type": "memory", "op": "extract_accept", "id": out["memory_id"]})
        return out

    # ----- entity matching (WP-24): operator only; no MCP tool merges (decisions.md #63) -----

    def _entity_scope(p, scope: Scope | None) -> Scope:
        return narrow(p, scope)[0] if scope else (Scope.project if Scope.project in p.allowed_scopes
                                                   else p.allowed_scopes[0])

    @app.get("/v1/entity/aliases")
    async def entity_aliases(req: Request, scope: Scope | None = None):
        p = profile(req, "operator")
        sc = narrow(p, scope)[0] if scope else None
        out = await call("entity", lambda: d.capture.aliases(p.namespace, sc))
        return {"aliases": [a.model_dump(mode="json") for a in out if a.scope in p.allowed_scopes]}

    @app.get("/v1/entity/suggest")
    async def entity_suggest(req: Request, scope: Scope | None = None):
        p = profile(req, "operator")
        sc = _entity_scope(p, scope)
        return {"scope": sc.value, "suggestions": await call("entity", lambda: d.capture.suggest(p.namespace, sc))}

    @app.post("/v1/entity/merge")
    async def entity_merge(req: Request, body: EntityMergeIn):
        p = profile(req, "operator")
        sc = _entity_scope(p, body.scope)
        out = await call("entity", lambda: d.capture.merge(p.namespace, sc, body.alias, body.canonical, body.apply,
                                                          body.reason, body.idempotency_key))
        if out.applied and not out.replayed:
            d.publish({"type": "entity", "op": "merge", "id": str(out.alias.id)})
        return out.model_dump(mode="json")

    @app.post("/v1/entity/unmerge")
    async def entity_unmerge(req: Request, body: EntityUnmergeIn):
        p = profile(req, "operator")

        def _do():
            from humanai.graph import NotFound
            a = d.capture.store.get_alias(p.namespace, body.alias_id)
            if a is None or a.scope not in p.allowed_scopes:
                raise NotFound(body.alias_id)
            return d.capture.unmerge(p.namespace, body.alias_id, body.apply)
        out = await call("entity", _do)
        if out.applied and not out.replayed:
            d.publish({"type": "entity", "op": "unmerge", "id": str(out.alias.id)})
        return out.model_dump(mode="json")

    @app.post("/v1/retention")
    async def retention(req: Request, body: RetentionIn):
        p = profile(req, "operator")
        from dataclasses import asdict
        if body.action == "status":
            return await call("retention", d.retention.status)
        if body.action == "dry_run":
            ns = p.namespace if body.namespace_only else None
            out = await call("retention", lambda: d.retention.dry_run(body.limit, ns, body.days_ahead))
            return {"dry_run": True, "decisions": [asdict(x) for x in out],
                    "summary": {a: sum(x.action == a for x in out) for a in ("archive", "expire", "keep")}}
        if body.action == "run":
            return await call("retention", d.retention.run_to_end)
        if body.action == "archived":
            recs = await call("retention", lambda: d.capture.archived(p.namespace, p.allowed_scopes,
                                                                      body.limit or s.ui.list_limit))
            return {"archived": [{"id": str(r.id), "version": r.record_version, "content": r.content,
                                  "reason": r.retention.policy} for r in recs]}
        raise ApiError("invalid_argument", "action must be status, dry_run, run or archived")

    # ----- inspection, export/import (WP-18) -----

    @app.get("/v1/tasks")
    async def tasks(req: Request, view: str = "all", limit: int | None = None):
        """This namespace's recent tasks: all | conversation | reflection | outcome | open."""
        p = profile(req)
        if view not in d.ledger.TASK_FILTERS:
            raise ApiError("invalid_argument", f"view must be one of {sorted(d.ledger.TASK_FILTERS)}")
        n = max(1, min(limit or s.ui.list_limit, s.ui.list_limit))
        return {"tasks": [_task_view(t) for t in await call("tasks", lambda: d.ledger.recent(p.namespace, view, n))]}

    @app.get("/v1/tasks/{task_id}")
    async def task_trace(req: Request, task_id: str):
        """One task's trace on demand: acts (operation, status, receipt, evidence, cost), receipts, open requests."""
        p = profile(req)

        def _do():
            t = _own_task(d, p, task_id)
            return {"task": _task_view(t), "payload": t["payload"],
                    "acts": [{"result": a["result"].model_dump(mode="json"), "critic": a["critic"]}
                             for a in d.ledger.acts(task_id)],
                    "receipts": [r.model_dump(mode="json") for r in d.ledger.receipts(task_id)],
                    "pending_requests": [d.provider_store.contract(r).model_dump(mode="json")
                                         for r in (d.provider_store.pending(task_id) if d.provider_store else [])]}
        return await call("task", _do)

    @app.get("/v1/goals")
    async def goals(req: Request, status: str = "open"):
        """This client's goals (open = proposed/active/blocked/paused, all, or one status) with readiness."""
        from humanai.contracts import GoalStatus
        from humanai.graph.store import OPEN_GOALS
        p = profile(req)
        sts = list(OPEN_GOALS) if status == "open" else [x.value for x in GoalStatus] if status == "all" else [status]
        if not set(sts) <= {x.value for x in GoalStatus}:
            raise ApiError("invalid_argument", "status must be open, all or a goal status")

        def _do():
            out = []
            for g in d.graph.goals_in(p.namespace, p.allowed_scopes, sts, s.ui.list_limit):
                a = d.goals.status(g) if d.goals else None
                out.append({"goal": g.model_dump(mode="json"), "ready": a.ready if a else None,
                            "blocked_reasons": a.reasons if a else []})
            return {"goals": out}
        return await call("goals", _do)

    @app.get("/v1/export")
    async def export_ns(req: Request, namespace: str | None = None):
        """Versioned JSON export of one namespace (default: the profile's). Operator only."""
        from humanai import importexport
        p = profile(req, "operator")
        return await call("export", lambda: importexport.export(d.graph, namespace or p.namespace))

    @app.post("/v1/import")
    async def import_ns(req: Request, body: ImportIn):
        """Dry run (default) or import into the chosen namespace through the capture door. An invalid document or
        plan answers invalid_argument with the full report and writes nothing. Operator only."""
        from humanai import importexport
        p = profile(req, "operator")
        ns = body.namespace or p.namespace
        rep = await call("import", lambda: importexport.run(d.capture, d.graph, body.document, ns, p.allowed_scopes,
                                                            body.dry_run, s.importexport.report_items))
        if not rep["valid"]:
            raise ApiError("invalid_argument", rep["detail"] + ": " + "; ".join(rep["errors"][:5]), False, rep)
        if rep.get("written"):
            d.publish({"type": "memory", "op": "import", "namespace": ns})
        return rep

    # ----- MCP companion tools -----

    @app.post("/v1/tools/{name}")
    async def tool(req: Request, name: str):
        if name not in MCP_TOOLS:
            raise ApiError("invalid_argument", f"unknown tool {name!r}")
        p = profile(req)
        try:
            inp = MCP_TOOLS[name][0].model_validate(await req.json())
        except (ValidationError, json.JSONDecodeError) as e:
            raise ApiError("invalid_argument", str(e)) from e
        out = await call(name, lambda: TOOLS[name](d, p, inp))
        if name in ("experience_record", "memory_correct", "outcome_record"):
            d.publish({"type": "memory", "op": name})
        return out.model_dump(mode="json")

    # ----- events -----

    @app.get("/v1/events")
    async def events(req: Request):
        profile(req, activity=False)
        q: asyncio.Queue = asyncio.Queue(maxsize=s.daemon.sse_queue_size)
        d.subscribers.add(q)

        async def gen():
            try:
                yield f"data: {json.dumps({'type': 'hello', 'pid': os.getpid()})}\n\n"
                while d.exit_reason is None:
                    try:
                        ev = await asyncio.wait_for(q.get(), s.daemon.sse_keepalive_seconds)
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if ev is None:
                        break
                    yield f"data: {json.dumps(ev)}\n\n"
            finally:
                d.subscribers.discard(q)
        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


def _eq(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode(), b.encode())


# ---------------- tool implementations (blocking; run in worker threads) ----------------

def _view(d, p: ClientProfile, scopes: list[Scope]):
    from humanai.retrieval import View
    return View(p.namespace, tuple(scopes), user_namespace=d.s.auth.user_namespace)


def _context(d, p: ClientProfile, query: str, scope: Scope | None, budget: int | None):
    from humanai.retrieval import Query
    view = _view(d, p, narrow(p, scope))
    pkt = d.retrieval.context(Query(query, view, token_budget=budget))
    d.capture.record_access([ns for ns, _ in view.groups()], [str(i.memory_id) for i in pkt.items])  # SPEC 5.1
    return pkt.model_copy(update={"continuity": d.selfstate.projection({ns for ns, _ in view.groups()}, pkt)})


def t_context_get(d, p, inp):
    return _context(d, p, inp.query, inp.scope, inp.token_budget)


def t_memory_search(d, p, inp):
    from humanai.retrieval import Query
    tr = (inp.time_range.start, inp.time_range.end) if inp.time_range else None
    res = d.retrieval.search(Query(inp.query, _view(d, p, narrow(p, inp.scope)),
                                   kinds=tuple(inp.kinds) if inp.kinds else None, time_range=tr))
    if res.mode not in SearchMode.__members__:
        raise ApiError("degraded", f"no search mode available: {res.degraded}", True,
                       {"missing_capability": "search"})
    hits = [SearchHit(record=h.record, score=round(h.score, 6), reason="; ".join(h.reasons) or "match")
            for h in res.hits[:inp.limit or d.s.retrieval.max_items]]
    d.capture.record_access(sorted({h.record.namespace for h in hits}), [str(h.record.id) for h in hits])
    return MemorySearchOut(hits=hits, mode=SearchMode(res.mode), degraded=res.degraded)


def t_memory_get(d, p, inp):
    ids = [str(i) for i in inp.ids]
    got = d.graph.get_memories(p.namespace, p.allowed_scopes, ids)
    if Scope.user in p.allowed_scopes and d.s.auth.user_namespace != p.namespace:
        got.update(d.graph.get_memories(d.s.auth.user_namespace, [Scope.user],
                                        [i for i in ids if i not in got]))
    return MemoryGetOut(records=list(got.values()), not_found=[i for i in inp.ids if str(i) not in got])


def t_experience_record(d, p, inp):
    from humanai.capture import Statement
    from humanai.contracts import Attribution, AttributionMode, MemoryKind
    ev = inp.event
    allowed = p.allowed_scopes
    scope = narrow(p, ev.scope)[0] if ev.scope else (Scope.project if Scope.project in allowed else allowed[0])
    st = Statement(content=ev.content, scope=scope, occurred_at=ev.occurred_at, kind=ev.kind_hint or MemoryKind.episodic,
                   source_actor=ev.source_actor, source_type=f"mcp:{p.client_kind.value}",
                   attribution=ev.attribution or Attribution(mode=AttributionMode.direct),
                   assertion=ev.assertion, evidence=ev.evidence, tags=ev.tags, questions=ev.questions, valid_from=ev.due_at,
                   **({} if ev.importance is None else {"importance": ev.importance}))
    ack = d.capture.remember(p.namespace, st, f"{p.namespace}:{inp.idempotency_key}", client_key=True)
    return ExperienceRecordOut(event_id=ack.event_id, memory_ids=[ack.memory_id] if ack.committed and ack.memory_id else [],
                               indexing_status=ack.indexing, extraction_pending=d.capture.reasoner is None,
                               replayed=ack.event_replayed or ack.resolution == "replayed",
                               disputed_with=ack.disputed_with, question=ack.question)


def t_memory_correct(d, p, inp):
    raw = f"{inp.memory_id}|{inp.expected_version}|{inp.correction}"
    if inp.close or inp.due_at:
        raw += f"|{inp.close or ''}|{inp.due_at.isoformat() if inp.due_at else ''}"
    if inp.value is not None:
        raw += f"|value={inp.value}"
    if inp.questions is not None:
        raw += f"|questions={inp.questions}"
    key = hashlib.sha256(raw.encode()).hexdigest()[:32]
    ack = d.capture.correct(p.namespace, p.allowed_scopes, str(inp.memory_id), inp.correction, inp.expected_version,
                            idempotency_key=f"{p.namespace}:correct:{key}", evidence=inp.evidence,
                            occurred_at=datetime.now(timezone.utc), close=inp.close, due_at=inp.due_at,
                            client=p.client_kind.value, value=inp.value, questions=inp.questions)
    if not ack.committed or not ack.memory_id:
        raise ApiError("unavailable", f"correction not committed: {ack.detail or ack.resolution}", True)
    return MemoryCorrectOut(memory_id=ack.memory_id, record_version=ack.version, indexing_status=ack.indexing,
                            supersedes=inp.memory_id if str(inp.memory_id) in ack.superseded else None,
                            cleared_value=ack.cleared_value, disputed_with=ack.disputed_with, question=ack.question)


def _default_scope(p: ClientProfile, scope: Scope | None) -> tuple[Scope, list[Scope]]:
    scopes = narrow(p, scope)
    return (scope or (Scope.project if Scope.project in scopes else scopes[0])), scopes


def _task_ns(d, r: dict) -> str | None:
    t = d.ledger.get(r["task_id"]) if r.get("task_id") else None
    return t["namespace"] if t else None


def _task_view(t: dict) -> dict:
    def at(x):
        return datetime.fromtimestamp(x, timezone.utc).isoformat() if x else None
    st = t.get("stimulus") or {}
    return {"id": t["id"], "origin": t["origin"], "kind": st.get("kind"), "objective": st.get("content"),
            "state": t["state"], "publication": t["publication"], "episode_id": t["episode_id"], "summary": t["summary"],
            "attempts": t["attempts"], "idle_unit": (t.get("payload") or {}).get("idle_unit"),
            "created_at": at(t["created_at"]), "updated_at": at(t["updated_at"])}


def _own_task(d, p: ClientProfile, task_id) -> dict:
    t = d.ledger.get(str(task_id))
    if t is None or t["namespace"] != p.namespace:
        raise ApiError("not_found", "no such task for this client")
    return t


def t_cognition_request(d, p, inp, wait: float | None = None):
    from humanai.cognition import stimulus
    from humanai.contracts import StimulusKind, TaskState
    from humanai.providers.base import WORKER_ROLE
    if WORKER_ROLE in p.roles:  # recursion guard (SPEC 9): a delegated worker reads/writes memory only
        raise ApiError("scope_denied", "a delegated worker cannot start another orchestrator job")
    scope, scopes = _default_scope(p, inp.scope)
    limits = inp.limits.model_dump(exclude_none=True) if inp.limits else {}
    t, _ = d.scheduler.submit(p.namespace, stimulus(StimulusKind.user_turn, p.namespace, scope, inp.objective),
                              {"scopes": [x.value for x in scopes], "limits": limits})
    t = d.scheduler.run_foreground(t["id"], wait)
    return CognitionRequestOut(task_id=t["id"], state=TaskState(t["state"]))


def t_cognition_status(d, p, inp):
    from humanai.contracts import PublicationState, TaskState
    t = _own_task(d, p, inp.task_id)
    q = d.provider_store.pending(t["id"]) if d.provider_store else []
    return CognitionStatusOut(task_id=t["id"], state=TaskState(t["state"]), publication=PublicationState(t["publication"]),
                              pending_request=d.provider_store.contract(q[0]) if q else None,
                              act_result_ids=[a["result"].id for a in d.ledger.acts(t["id"])], summary=t["summary"])


def t_cognition_cancel(d, p, inp):
    from humanai.contracts import TaskState
    _own_task(d, p, inp.task_id)
    d.scheduler.cancel(str(inp.task_id))
    if d.provider_store:  # a cancelled task's open requests can no longer be approved
        d.provider_store.close_for_task(str(inp.task_id), "task cancelled")
    return CognitionCancelOut(task_id=inp.task_id, state=TaskState(d.ledger.get(str(inp.task_id))["state"]))


def t_outcome_record(d, p, inp):
    """Commit the outcome's receipt locally first, then publish the episode to Neo4j idempotently (SPEC 4)."""
    from humanai.cognition import receipt, stimulus
    from humanai.contracts import OutcomeKind, PublicationState, ReceiptKind, StimulusKind, TaskState
    scope, _ = _default_scope(p, None)
    r = inp.result
    content = (f"Outcome of run {inp.run_id}: {r.outcome.value}: {r.summary}"
               + (f" (exit {r.exit_status})" if r.exit_status is not None else ""))
    state = {OutcomeKind.success: TaskState.succeeded, OutcomeKind.cancelled: TaskState.cancelled}.get(
        r.outcome, TaskState.failed)
    rc = receipt(ReceiptKind.tool_run if r.exit_status is not None else ReceiptKind.provider_run, inp.run_id,
                 r.exit_status)
    publish = {"namespace": p.namespace, "scope": scope.value, "content": content, "source_actor": "provider",
               "evidence": ", ".join(inp.evidence) or None}
    t, created = d.ledger.record_outcome(p.namespace, stimulus(StimulusKind.tool_result, p.namespace, scope, content,
                                                               inp.evidence), state, content, rc, publish,
                                         f"{p.namespace}:outcome:{inp.idempotency_key}")
    if t["publication"] == PublicationState.pending.value:
        d.controller.publish(t)
        t = d.ledger.get(t["id"])
    return OutcomeRecordOut(outcome_id=t["id"], episode_id=t["episode_id"],
                            publication=PublicationState(t["publication"]), replayed=not created)


def t_goal_upsert(d, p, inp):
    """Namespace comes from the profile; the scope may only narrow it; validation and the executive in `goals`."""
    narrow(p, inp.goal.scope)
    g = d.goals.upsert(inp.goal.model_copy(update={"namespace": p.namespace}), inp.expected_version)
    return GoalUpsertOut(goal_id=g.id, version=g.version)


def t_goal_status(d, p, inp):
    g = d.goals.get(p.namespace, p.allowed_scopes, str(inp.goal_id))
    if g is None:
        raise ApiError("not_found", "no such goal for this client")
    a = d.goals.status(g)
    return GoalStatusOut(goal=g, ready=a.ready, blocked_reasons=a.reasons, unblock_hints=a.hints)


TOOLS: dict[str, Any] = {"context_get": t_context_get, "memory_search": t_memory_search, "memory_get": t_memory_get,
                         "experience_record": t_experience_record, "memory_correct": t_memory_correct,
                         "cognition_request": t_cognition_request, "cognition_status": t_cognition_status,
                         "cognition_cancel": t_cognition_cancel, "outcome_record": t_outcome_record,
                         "goal_upsert": t_goal_upsert, "goal_status": t_goal_status}
