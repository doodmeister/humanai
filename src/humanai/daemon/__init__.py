"""The single application daemon (SPEC 3, 3.1, 3.3).

One process per data root owns the graph driver, the embedding model, the LanceDB handles, the projector
and every background worker. CLI and MCP bridges are HTTP clients of it. Ownership is an OS lock on
`run/daemon.lock` held for the daemon's lifetime, so a second daemon fails cleanly. Endpoint metadata
(port, pid, control token) is published in the user-only `run/daemon.json`.
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets as _rand
import socket
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field

import psutil

from humanai.lifecycle import registry, secrets
from humanai.lifecycle.state import read_state, update_state
from humanai.settings import Layout, Settings

log = logging.getLogger(__name__)
LOOPBACK = ("127.0.0.1", "::1", "localhost")


class DaemonBusy(Exception):
    """Another daemon owns this data root."""


# ---------------- idle tracking (pure; controlled clock in tests) ----------------

class IdleTracker:
    """Idle auto-shutdown decision (SPEC 3.3): the window must have elapsed since the last counted
    activity AND every hold must be clear. Status/health and background work never call `touch`."""

    def __init__(self, window_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.window, self.clock = window_seconds, clock
        self.last = clock()

    def touch(self) -> None:
        self.last = self.clock()

    def idle_for(self) -> float:
        return self.clock() - self.last

    def decide(self, holds: dict[str, Callable[[], str | None]]) -> tuple[bool, list[str]]:
        if self.window <= 0:
            return False, ["idle shutdown disabled"]
        if self.idle_for() < self.window:
            return False, [f"last activity {self.idle_for():.0f}s ago (< {self.window:.0f}s)"]
        held = active_holds(holds)
        return not held, held


def active_holds(holds: dict[str, Callable[[], str | None]]) -> list[str]:
    held = []
    for name, fn in holds.items():
        try:
            why = fn()
        except Exception as e:  # a hold that cannot be evaluated holds: never stop on a guess
            log.exception("idle check: hold %s could not be evaluated", name)
            why = f"check failed: {type(e).__name__}: {e}"
        if why:
            held.append(f"{name}: {why}")
    return held


def _stderr_is_file() -> bool:
    """True when `start` launched this daemon (stderr = logs/daemon.log), False for a foreground `serve`."""
    try:
        return stat.S_ISREG(os.fstat(sys.stderr.fileno()).st_mode)
    except (AttributeError, OSError, ValueError):
        return False


# ---------------- in-flight work and drain ----------------

@dataclass
class WorkItem:
    kind: str
    detail: str
    started_at: float = field(default_factory=time.time)


class Work:
    """Everything the daemon is doing right now; drain waits for it and reports what did not finish."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self._items: dict[str, WorkItem] = {}
        self._lock = threading.Lock()
        self.completed = 0
        self.clock, self.sleep = clock, sleep

    @contextmanager
    def track(self, kind: str, detail: str = ""):
        wid = uuid.uuid4().hex
        with self._lock:
            self._items[wid] = WorkItem(kind, detail)
        try:
            yield
        finally:
            with self._lock:
                self._items.pop(wid, None)
                self.completed += 1

    def active(self) -> list[WorkItem]:
        with self._lock:
            return list(self._items.values())

    def drain(self, deadline: float, poll: float = 0.1) -> list[WorkItem]:
        """Wait until nothing is in flight or `deadline` (clock time) passes; return what is left."""
        while self.active() and self.clock() < deadline:
            self.sleep(poll)
        return self.active()


# ---------------- the daemon ----------------

class Daemon:
    def __init__(self, s: Settings, layout: Layout, clock: Callable[[], float] = time.monotonic):
        if s.daemon.host not in LOOPBACK:
            raise ValueError(f"daemon.host {s.daemon.host!r} is not loopback; refusing to listen on it")
        self.s, self.layout, self.clock = s, layout, clock
        self.idle = IdleTracker(s.lifecycle.idle_shutdown_minutes * 60, clock)
        self.work = Work(clock)
        self.holds: dict[str, Callable[[], str | None]] = {
            "in-flight work": lambda: ", ".join(sorted({w.kind for w in self.work.active()})) or None,
            "outbox backlog": self._backlog,
        }  # WP-10 (ledger tasks, approvals, maintenance batches) and WP-11 (commitments) register more
        self.control_token = _rand.token_urlsafe(s.auth.token_bytes)
        self.started = time.time()
        self.cold_start: dict[str, float] = {}
        self.exit_reason: str | None = None
        self.server = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.subscribers: set[asyncio.Queue] = set()
        self.port = 0
        self.graph = self.embedder = self.index = self.capture = self.retrieval = self.selfstate = None
        self.ledger = self.controller = self.scheduler = self.goals = self.retention = self.learning = self.reflection = None
        self.extraction = self.purge = None
        self.provider_store = None
        self.providers: dict = {}  # WP-13: enabled, available adapters by name
        self.provider_diag: dict = {}
        self.last_reconcile: dict = {}
        self.last_background: dict = {}
        self.vector_generation = ""
        from humanai.auth import ProfileStore
        self.profiles = ProfileStore(s, layout)

    # ----- services -----

    def open_services(self) -> None:
        from humanai.capture import CaptureService
        from humanai.embedding import shared
        from humanai.graph import GraphStore
        from humanai.retrieval import RetrievalService
        from humanai.vector import VectorIndex, current_generation

        t0 = time.monotonic()
        self.graph = GraphStore.open(self.s, self.layout)  # applies pending migrations
        t1 = time.monotonic()
        self.embedder = shared(self.s, self.layout)
        self.embedder.embed(["warm-up"], query=True)  # the model is loaded and usable, not just constructed
        t2 = time.monotonic()
        self.index = VectorIndex.open_current(self.s, self.layout, self.embedder.version, self.embedder.dim)
        self.vector_generation = current_generation(self.layout)
        self.capture = CaptureService(self.s, self.graph, self.index, self.embedder)
        self.capture.deletion_ledger = self.layout.deletions_file  # WP-12: survives restore of an older backup
        from humanai.retention import RetentionService
        self.retention = RetentionService(self.s, self.layout, self.capture)
        self.retrieval = RetrievalService(self.s, self.graph, self.index, self.embedder, capture=self.capture)
        from humanai.selfstate import SelfState
        self.selfstate = SelfState(self.s, self.layout)  # WP-09: identity + working self, loaded with decay
        from humanai.cognition import Controller
        from humanai.ledger import Ledger
        from humanai.scheduler import Scheduler
        self.ledger = Ledger(self.layout.ledger)  # WP-10: tasks, leases, budgets, receipts, egress audit
        self.open_providers()
        # the first enabled provider that is available reasons for the controller (`[providers] enabled` order);
        # switching providers changes only this, never the memory, identity or goals the cycle works from
        reasoner = next((self.providers[n].reasoner() for n in self.s.providers.enabled if n in self.providers), None)
        self.controller = Controller(self.s, self.layout, self.ledger, capture=self.capture, retrieval=self.retrieval,
                                     selfstate=self.selfstate, reasoner=reasoner)
        self.controller.providers = self.providers
        from humanai.learning import Learning  # WP-15: procedures, capability estimates, patterns, chapters
        self.learning = Learning(self.s, self.layout, self.capture, ledger=self.ledger, selfstate=self.selfstate,
                                 versions=lambda n: (self.provider_diag.get(n) or {}).get("version") or "")
        self.controller.learning = self.learning
        self.scheduler = Scheduler(self.s, self.ledger, self.controller, hold_reason=self._sched_hold,
                                   selfstate=self.selfstate, clock=self.clock)
        self.holds.update(self.scheduler.holds())
        from humanai.reflection import ReflectionService  # WP-16: idle reflection and dream units
        self.reflection = ReflectionService(self.s, self.ledger, self.learning, self.capture, self.selfstate)
        self.controller.reflection = self.scheduler.reflection = self.reflection
        from datetime import datetime, timezone

        from humanai.goals import GoalService
        self.goals = GoalService(self.s, self.layout, self.capture, self.ledger, owner=self.scheduler.owner,
                                 controller=self.controller, cancel=self.scheduler.cancel,
                                 started_at=datetime.fromtimestamp(self.started, timezone.utc),
                                 notify=lambda note: self.publish({"type": "notification", **note}))
        self.controller.goals = self.goals  # WP-11: plan_goal
        self.holds["commitments"] = self.goals.hold  # due within idle_hold_horizon_minutes
        from humanai.extraction import ExtractionService  # WP-20: reviewable extraction of submitted notes
        self.extraction = ExtractionService(self.s, self.capture, self.ledger)
        self.controller.extraction = self.extraction
        from humanai.purge import Purge
        self.purge = Purge(self.s, self.layout, self.graph, self.ledger, lambda: self.index)  # WP-33
        self.last_reconcile = self.scheduler.startup()  # tasks cut off by a crash/kill; pending publications
        self.last_reconcile["extraction_enqueued"] = self.extraction.reconcile()  # crash between event and enqueue
        self.last_reconcile["extraction_scrubbed"] = self.extraction.sweep()  # sources that went while stopped
        self.cold_start.update(graph_open_seconds=round(t1 - t0, 2), embedding_load_seconds=round(t2 - t1, 2))

    def open_providers(self) -> None:
        """WP-13: provider runs/requests store (runs left active by a kill are interrupted) and the explicitly
        enabled adapters whose CLI is installed and authenticated; others are reported, never silently switched."""
        from dataclasses import asdict

        from humanai.providers.base import Store
        self.provider_store = Store(self.layout.ledger)
        self.last_provider_reconcile = self.provider_store.reconcile()
        for name in self.s.providers.enabled:
            if name == "claude":
                from humanai.providers.claude import ClaudeAdapter as A
            elif name == "codex":
                from humanai.providers.codex import CodexAdapter as A
            else:
                self.provider_diag[name] = {"available": False, "detail": f"no adapter named {name!r}"}
                continue
            ad = A(self.s, self.layout, self.provider_store, profiles=self.profiles)
            dg = ad.diagnose()
            self.provider_diag[name] = asdict(dg)
            if dg.available:
                self.providers[name] = ad

    def provider_tick(self) -> None:
        """Expired approval/input requests are rejects: their tasks resume without the action."""
        for r in self.provider_store.expire_due():
            if r and r["task_id"]:
                self.resume_task(r["task_id"])

    def resume_task(self, task_id: str) -> bool:
        """A waiting task whose request was decided goes back to the queue; a foreground one runs now."""
        if not self.ledger.wake(task_id):
            return False
        if self.ledger.get(task_id)["origin"] == "foreground" and not self.scheduler.stopping:
            self.scheduler.run_foreground(task_id, wait=0)
        return True

    def close_services(self) -> None:
        if self.provider_store:
            self.provider_store.close()
        if self.ledger:
            self.ledger.close()
        if self.learning:
            self.learning.close()
        if self.retrieval:
            self.retrieval.close()
        if self.graph:
            self.graph.close()

    def swap_index(self, gen: str) -> None:
        from humanai.vector import VectorIndex
        new = VectorIndex.open_current(self.s, self.layout, self.embedder.version, self.embedder.dim)
        self.index = self.capture.index = self.retrieval.index = new
        self.vector_generation = gen

    def _sched_hold(self) -> str | None:
        """No scheduling while paused, stopped, off or shutting down (memory keeps serving)."""
        st = read_state(self.layout)
        if self.exit_reason is not None:
            return f"shutting down ({self.exit_reason})"
        if st.get("mode", "on") != "on":
            return f"mode {st['mode']}"
        return "paused" if st.get("paused") else None

    def _backlog(self) -> str | None:
        n = self.graph.outbox_pending_count() if self.graph else 0
        return f"{n} outbox events pending" if n else None

    # ----- events (SSE) -----

    def publish(self, event: dict) -> None:
        """Thread-safe: deliver to every subscriber; a full queue drops its oldest event."""
        if self.loop is None:
            return

        def _put():
            for q in list(self.subscribers):
                if q.full():
                    q.get_nowait()
                q.put_nowait(event)
        self.loop.call_soon_threadsafe(_put)

    # ----- background loop -----

    def background_pass(self, maintain: bool, retain: bool = False) -> None:
        """Bounded, non-activity work: one projection pass when there is backlog, ANN maintenance when due,
        one retention batch when due (WP-12)."""
        from humanai.projector import project_once
        with self.work.track("background", "projection/maintenance"):
            out = {}
            if self.graph.outbox_pending_count():
                st = project_once(self.s, self.graph, self.index, self.embedder)
                out["projection"] = {"events": st.events, "acked": st.acked, "failed": st.failed}
            if maintain:
                from humanai.projector import PROJECTION_LOCK
                with PROJECTION_LOCK:
                    out["maintenance"] = self.index.maintain()
            if retain:
                r = self.retention.run_batch()
                out["retention"] = {"run": r["run"], "phase": r["phase"], "counts": r["counts"]}
                out["extraction_scrubbed"] = self.extraction.sweep()  # previews of expired/scrubbed notes (WP-20)
            if out:
                self.last_background = {"at": time.time(), **out}

    def purge_pass(self) -> None:
        """WP-33: clear the text of deleted records from the files, if any was deleted since the last time."""
        with self.work.track("background", "clearing deleted text"):
            self.purge.run()

    async def background_loop(self) -> None:
        next_purge = self.clock()
        next_maint = self.clock() + self.s.daemon.maintain_interval_seconds
        retain_every = self.s.retention.interval_minutes * 60  # 0 = retention only on request
        next_retain = self.clock() + retain_every
        while self.exit_reason is None:
            await asyncio.sleep(self.s.daemon.tick_seconds)
            if self.exit_reason is not None:
                break
            due = self.clock() >= next_maint
            if due:
                next_maint = self.clock() + self.s.daemon.maintain_interval_seconds
            retain = retain_every > 0 and self.clock() >= next_retain
            try:
                await asyncio.to_thread(self.background_pass, due, retain)
            except Exception as e:  # reported in status; the next tick retries (outbox is durable)
                log.exception("background pass failed (projection, index maintenance or retention)")
                self.last_background = {"at": time.time(), "error": f"{type(e).__name__}: {e}"}
            if retain:  # a run in progress continues one batch per tick; a new run waits for the interval
                next_retain = self.clock() + (0 if self.retention.state().get("run") else retain_every)
            if self.clock() >= next_purge:
                next_purge = self.clock() + self.s.purge.check_seconds
                try:
                    await asyncio.to_thread(self.purge_pass)
                except Exception:  # kept in status; tried again at the next check
                    log.exception("clearing deleted text from the stores failed")
            try:
                await asyncio.to_thread(self.goals.tick)  # executive pass + due commitments; no model, no activity
            except Exception as e:
                log.exception("goals and commitments pass failed")
                self.goals.last = {"at": time.time(), "error": f"{type(e).__name__}: {e}"}
            try:
                await asyncio.to_thread(self.provider_tick)  # approval/input expiry (= reject); no model
            except Exception as e:
                log.exception("provider request expiry failed")
                self.provider_diag["tick_error"] = f"{type(e).__name__}: {e}"
            try:
                await asyncio.to_thread(self.scheduler.tick)  # cheap eligibility check; never counts as activity
            except Exception as e:
                log.exception("scheduler check failed")
                self.scheduler.last_check = {"at": time.time(), "error": f"{type(e).__name__}: {e}"}
            stop, _ = await asyncio.to_thread(self.idle.decide, self.holds)
            if stop:
                self.request_exit("idle")

    # ----- lifecycle -----

    def request_exit(self, reason: str) -> None:
        if self.exit_reason is None:
            self.exit_reason = reason
        self.publish({"type": "shutdown", "reason": self.exit_reason})
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._end_streams)
        if self.server is not None:
            self.server.should_exit = True

    def _end_streams(self) -> None:
        for q in list(self.subscribers):
            if q.full():
                q.get_nowait()
            q.put_nowait(None)  # sentinel: SSE generators finish so the server can drain

    def finish(self, deadline: float) -> None:
        """Drain (bounded), record what was interrupted, close stores; on idle also stop the owned Neo4j."""
        for ad in self.providers.values():  # active provider runs stop now and are recorded interrupted
            ad.shutdown()
        workers = self.scheduler.stop(deadline) if self.scheduler else []  # cancels running cycles first
        left = self.work.drain(deadline)
        reason = self.exit_reason or "signal"
        log.info("stopping: reason %s, %d requests completed, %d interrupted", reason, self.work.completed,
                 len(left) + len(workers))
        update_state(self.layout, last_drain={
            "at": time.time(), "reason": reason, "completed": self.work.completed,
            "interrupted": [{"kind": w.kind, "detail": w.detail, "started_at": w.started_at} for w in left]
            + [{"kind": "cognition", "detail": n} for n in workers]})
        self.close_services()
        if reason == "idle":
            self._idle_stop_stack()
        meta = secrets.read(self.layout.daemon_file)
        if meta.get("pid") == os.getpid():
            secrets.write(self.layout.daemon_file, {**meta, "clean_exit": reason, "exited_at": time.time()})

    def _idle_stop_stack(self) -> None:
        """Idle stop is not `stop`: the mode stays `on` and the login entry is untouched. A user-managed
        Neo4j is never in the registry, so it is never stopped."""
        from humanai.lifecycle import control
        try:
            with registry.lifecycle_lock(self.layout, self.s.lifecycle.lock_wait_seconds):
                update_state(self.layout, last_shutdown_reason="idle", last_shutdown_at=time.time())
                control.shutdown(self.s, self.layout, self.s.lifecycle.stop_timeout_seconds,
                                 say=lambda m: print(m, file=sys.stderr),
                                 exclude_pids={os.getpid(), os.getppid()})  # self and its venv launcher
        except registry.LockBusy:
            print("idle stop: lifecycle lock busy; Neo4j left running (stop/off will handle it)", file=sys.stderr)

    def _note_crash(self) -> None:
        prev = secrets.read(self.layout.daemon_file)
        st = read_state(self.layout)
        if prev and not prev.get("clean_exit") and st.get("last_shutdown_at", 0) < prev.get("started_at", 0):
            update_state(self.layout, last_shutdown_reason="crash", last_shutdown_at=time.time())

    def status(self) -> dict:
        from humanai.doctor import source_hash
        st = read_state(self.layout)
        p = psutil.Process()
        holds = active_holds(self.holds)  # what would keep the stack up right now (idle shutdown or not)
        return {
            "pid": os.getpid(), "port": self.port, "log_to_file": _stderr_is_file(), "source_hash": self.source_hash, "source_hash_on_disk": source_hash(),
            "started_at": self.started, "uptime_seconds": round(time.time() - self.started, 1),
            "cold_start": {**st.get("last_start", {}), **self.cold_start},
            "paused": bool(st.get("paused")), "vector_owner_pid": os.getpid(), "vector_generation": self.vector_generation,
            "idle_shutdown_minutes": self.s.lifecycle.idle_shutdown_minutes,
            "idle_seconds": round(self.idle.idle_for(), 1), "holds": holds,
            "in_flight": [w.kind for w in self.work.active()],
            "projection_lag": self.graph.outbox_pending_count() if self.graph else None,
            "last_background": self.last_background, "subscribers": len(self.subscribers),
            "cpu_percent": p.cpu_percent(interval=None), "rss_mb": round(p.memory_info().rss / 2**20, 1),
            "packet_cache_hits": getattr(self.retrieval, "cache_hits", 0),
            "latency": self.retrieval.stage_latency() if self.retrieval else None,
            "self": self.selfstate.summary() if self.selfstate else None,
            "cognition": {**self.scheduler.status(), "last_reconcile": self.last_reconcile} if self.scheduler else None,
            "goals": self.goals.summary() if self.goals else None,
            "retention": {k: v for k, v in self.retention.state().items() if k != "last_batch"} if self.retention else None,
            "purge": self.purge.status() if self.purge else None,
            "learning": self.learning.summary() if self.learning else None,
            "budgets": self._budgets(),
            "reflection": self.reflection.summary() if self.reflection else None,
            "providers": {"enabled": self.s.providers.enabled, "diagnosis": self.provider_diag,
                          "active_runs": {n: a.active() for n, a in self.providers.items()},
                          "pending_requests": len(self.provider_store.pending()) if self.provider_store else 0,
                          "reasoner": getattr(getattr(self.controller, "reasoner", None), "provider", None)},
        }

    def _budgets(self) -> dict | None:
        """Usage against the configured caps (SPEC 10), rolling 24 h; None before the ledger is open."""
        if getattr(self, "ledger", None) is None:
            return None
        b = self.s.budget
        return {"foreground_tokens_24h": self.ledger.tokens_used("foreground"),
                "background_tokens_24h": self.ledger.tokens_used("background"),
                "daily_background_tokens": b.daily_background_tokens, "cycle_tokens": b.cycle_tokens,
                "foreground_cycle_tokens": b.foreground_cycle_tokens, "max_model_calls": b.max_model_calls,
                "max_tool_actions": b.max_tool_actions}

    def run(self) -> int:
        """Foreground daemon. Returns a process exit code."""
        import uvicorn

        from humanai.api import create_app
        from humanai.daemon.logs import setup
        from humanai.doctor import source_hash

        setup(self.s.daemon.log_repeat_seconds)
        self.layout.ensure()
        fd = os.open(self.layout.daemon_lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            registry._lock(fd)
        except OSError:
            os.close(fd)
            owner = secrets.read(self.layout.daemon_file).get("pid", "?")
            raise DaemonBusy(f"another daemon (pid {owner}) owns {self.layout.root}; not starting a second one")
        try:
            self._note_crash()
            me = psutil.Process()
            if not any(e.pid == me.pid for e in registry.prune(self.layout)):  # foreground `serve` registers itself
                registry.add(self.layout, registry.owned_from(me, "daemon", stop="http", argv0="humanai serve"))
            self.source_hash = source_hash()
            t0 = time.monotonic()
            self.open_services()
            self.idle.touch()  # startup is not idleness: the idle window starts when the daemon can serve
            sock = socket.socket(socket.AF_INET6 if ":" in self.s.daemon.host else socket.AF_INET)
            sock.bind((self.s.daemon.host, self.s.daemon.port))
            self.port = sock.getsockname()[1]
            entries = registry.load(self.layout)
            for e in entries:
                if e.pid == me.pid:
                    e.ports = [self.port]
            registry.save(self.layout, entries)
            secrets.write(self.layout.daemon_file, {
                "pid": me.pid, "create_time": me.create_time(), "host": self.s.daemon.host, "port": self.port,
                "control_token": self.control_token, "source_hash": self.source_hash, "started_at": self.started})
            app = create_app(self, ready_t0=t0)
            cfg = uvicorn.Config(app, log_config=None, log_level="warning", access_log=False, lifespan="on",
                                 timeout_graceful_shutdown=max(1, int(self.s.daemon.drain_timeout_seconds)))
            self.server = uvicorn.Server(cfg)
            log.info("ready: pid %d, port %d, source %s", me.pid, self.port, self.source_hash)
            self.server.run(sockets=[sock])
            return 0
        finally:
            try:
                registry._unlock(fd)
            except OSError:
                pass
            os.close(fd)
