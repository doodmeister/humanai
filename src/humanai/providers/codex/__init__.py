"""Codex adapter (SPEC 9) on the official Codex Python SDK (`openai-codex`), driving `codex app-server` over stdio.

The SDK's low-level `CodexClient` is the JSON-RPC client (reader thread, router, typed models); App Server is used
directly because headless approvals need its server requests (`item/commandExecution/requestApproval`, ...), which
the SDK's high-level `Thread.run` can only accept or deny wholesale. The runtime is the native Codex binary pinned
with the SDK (`openai-codex-cli-bin`, locked by uv.lock; `[providers] codex_exe` overrides it); its login is the
operator's own Codex login (shared `CODEX_HOME`), never read by us.

Two profiles. Reasoning: read-only sandbox, an empty working directory, our own base instructions, shell/exec,
apps, plugins, web search and every MCP server off; any server request is refused and any tool item fails the run.
Execution: the run's cwd, sandbox `workspace-write` limited to the granted roots when `edit` is granted (else
read-only), approval policy `untrusted`, the operator's MCP servers disabled (checked after thread start; any still
active fails the run closed), and the memory bridge with a worker profile. Every approval/input server request
not already decided by a human persists a pending request and is answered `cancel`, which stops the turn before
the action executes.

The app-server child is put into a kill-on-close job and the ownership registry (`off` can stop it); cancellation,
a hard timeout and the token budget are polled and close the client; anything short of a `turn/completed` with
status `completed` (a cut stream, malformed JSON, a crash) ends `interrupted`/`failed`, never `completed`.
Nothing here sends on its own: `transmit` is reached only through the egress door.
"""
from __future__ import annotations

import collections
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from openai_codex import __version__ as SDK_VERSION
from openai_codex.client import CodexClient, CodexConfig, _prepend_path_dirs
from openai_codex.errors import TransportClosedError
from openai_codex.generated.v2_all import ConfigReadResponse, ListMcpServerStatusResponse

from humanai.cognition.egress import ProviderFailed, Reply
from humanai.contracts import ProviderEventType as E
from humanai.contracts import RequestKind, RunState, Usage
from humanai.lifecycle import registry
from humanai.lifecycle.procs import ChildJob
from humanai.providers.base import (DEPTH_ENV, PARENT_ENV, Capabilities, Diagnosis, Events, RunResult, RunSpec,
                                    Store, action_key, check_depth)
from humanai.providers.claude import MEMORY_TOOLS, GrantDenied, worker_profile
from humanai.settings import Layout, Settings

PROVIDER = "codex"
SERVICE_NAME = "humanai"  # thread metadata: service-owned threads are identifiable in the operator's Codex history
STDERR_TAIL = 20
WAIT_MESSAGE = "This action needs a human decision; the run stops here until then."
REASONING_SYSTEM = ("You are the reasoning component of a local assistant. You have no tools: answer from the text "
                    "you are given only, concisely, and follow any output format it asks for exactly.")
# server request method -> (request kind, action name, refusal that stops the turn, decline that lets it continue,
# acceptance); None = built from the request (permissions grant exactly what was asked, for this turn only)
APPROVALS = {
    "item/commandExecution/requestApproval": ("command", {"decision": "cancel"}, {"decision": "decline"},
                                              {"decision": "accept"}),
    "item/fileChange/requestApproval": ("file_change", {"decision": "cancel"}, {"decision": "decline"},
                                        {"decision": "accept"}),
    "item/permissions/requestApproval": ("permissions", {"permissions": {}}, {"permissions": {}}, None),
    "execCommandApproval": ("command", {"decision": "abort"}, {"decision": "denied"}, {"decision": "approved"}),
    "applyPatchApproval": ("file_change", {"decision": "abort"}, {"decision": "denied"}, {"decision": "approved"}),
}
INPUTS = {"item/tool/requestUserInput": ("user_input", {"answers": {}}),
          "mcpServer/elicitation/request": ("mcp_elicitation", {"action": "cancel"})}
READ_ACTIONS = {"read", "listFiles", "search"}  # Codex's own parse of a command (commandActions) that a `read` grant covers
RESUME_NOTE = ("Your previous action request was stopped before it ran: nothing executed. A human has now decided "
               "on it (below). If it was approved, run exactly the same action again now; if not, do not retry it.")
NOT_TOOLS = {"userMessage", "agentMessage", "reasoning", "plan", "hookPrompt", "contextCompaction",
             "enteredReviewMode", "exitedReviewMode"}  # every other thread item type is a tool use
CAPABILITIES = Capabilities(
    provider=PROVIDER, reasoning=True, execution=True, streaming=True, approvals=True, input_requests=True,
    cancellation=True, resume=True, usage=True, structured_output=True,
    limitations=("an approval/input request suspends the run (answered `cancel`); the human decision is applied by "
                 "resuming the thread, where exactly that action is accepted or declined when Codex asks again",
                 "Codex's sandbox allows reads anywhere; commands Codex classifies as known-safe may run without an "
                 "approval request inside the sandbox (no writes outside the granted roots)",
                 "usage has no USD cost (Codex reports tokens only); cached input is reported in run meta",
                 "the operator's ~/.codex/AGENTS.md instructions are loaded by Codex (instructions, not permissions)",
                 "structured output is validated by the controller (schema + bounded repair turns)"))


def find_exe(s: Settings) -> str | None:
    cfg = s.providers.codex_exe
    if cfg:
        return cfg if Path(cfg).is_file() else None
    try:
        from codex_cli_bin import bundled_codex_path
        return str(bundled_codex_path())
    except (ImportError, FileNotFoundError):
        return None


def _path_dirs(s: Settings) -> tuple[Path, ...]:
    """The pinned runtime's helper directory (its `rg`), as the SDK itself sets it up; none for an override."""
    if s.providers.codex_exe:
        return ()
    try:
        from codex_cli_bin import bundled_path_dir
        d = bundled_path_dir()
        return (d,) if d is not None else ()
    except (ImportError, FileNotFoundError):
        return ()


def _cmd(argv: list[str], t: float) -> tuple[int, str]:
    r = subprocess.run(argv, capture_output=True, text=True, timeout=t, stdin=subprocess.DEVNULL, encoding="utf-8",
                       errors="replace")
    return r.returncode, (r.stdout + r.stderr).strip()


def diagnose(s: Settings) -> Diagnosis:
    """Runtime path/version and login state from Codex's own documented commands (`--version`, `login status`; one
    bounded attempt each, SPEC 2.1); the operator's installed `codex` CLI is reported too. Token files are never
    read; only the login method is kept (never the masked key)."""
    t = s.providers.diagnose_timeout_seconds
    cli = shutil.which("codex")
    installed = "no `codex` CLI on PATH"
    if cli:
        try:
            installed = f"installed CLI {_cmd([cli, '--version'], t)[1].split()[-1]} at {cli}"
        except (OSError, subprocess.TimeoutExpired, IndexError) as e:
            installed = f"installed CLI at {cli} did not answer ({type(e).__name__})"
    exe = find_exe(s)
    if exe is None:
        return Diagnosis(PROVIDER, False, detail="missing binary: Codex runtime not found" + (
            f" at {s.providers.codex_exe}" if s.providers.codex_exe else " (openai-codex-cli-bin)") + f"; {installed}",
            action="run `uv sync` (installs the pinned runtime) or set [providers] codex_exe")
    try:
        _, v = _cmd([exe, "--version"], t)
        rc, a = _cmd([exe, "login", "status"], t)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Diagnosis(PROVIDER, False, exe, detail=f"Codex runtime did not answer: {type(e).__name__}: {e}")
    version = v.split()[-1] if v else None
    low = a.lower()
    logged = rc == 0 and "logged in" in low and "not logged in" not in low
    auth = {"loggedIn": logged, "authMethod": "chatgpt" if "chatgpt" in low else "api_key" if "api key" in low
            else None}
    if not logged:
        return Diagnosis(PROVIDER, False, exe, version, auth, detail=f"missing credential: Codex is not logged in; "
                         f"{installed}", action="run `codex login` yourself (the service never asks for or reads "
                                                "secrets)")
    return Diagnosis(PROVIDER, True, exe, version, auth, detail=f"codex runtime {version}, auth {auth['authMethod']}, "
                                                                 f"SDK {SDK_VERSION}; {installed}")


def grant_tools(s: Settings, tools) -> tuple[str, ...]:
    """A run's grant may only narrow `[providers] codex_grantable_tools`."""
    extra = [t for t in tools if t not in s.providers.codex_grantable_tools]
    if extra:
        raise GrantDenied(f"tools {extra} are not grantable for codex ([providers] codex_grantable_tools); commands "
                          "and anything else need a human approval at run time")
    return tuple(tools)


def _inside(path: str | None, cwd: str | None, roots: tuple[str, ...]) -> bool:
    if not isinstance(path, str) or not path:
        return False
    f = os.path.normcase(os.path.realpath(os.path.join(cwd or "", path)))
    return any(f == r or f.startswith(r.rstrip(os.sep) + os.sep)
               for r in (os.path.normcase(os.path.realpath(x)) for x in roots))


def granted(action: str, params: dict, items: dict, spec: RunSpec) -> bool:
    """The run's grant, applied to one server request (Codex asks for everything under `untrusted`): `edit` covers
    file changes whose every path is inside the granted roots; `read` covers commands that Codex itself parses as
    reads/listings/searches only, each inside the granted roots. Anything else needs a human."""
    if spec.kind != "execution":
        return False
    if action == "file_change" and "edit" in spec.allowed_tools:
        changes = (items.get(params.get("itemId")) or {}).get("changes") or []
        paths = [c.get("path") for c in changes if isinstance(c, dict)]
        return bool(paths) and not params.get("grantRoot") and all(_inside(x, spec.cwd, spec.roots) for x in paths)
    if action == "command" and "read" in spec.allowed_tools:
        acts = params.get("commandActions") or []
        cwd = params.get("cwd") or spec.cwd
        return bool(acts) and _inside(cwd, spec.cwd, spec.roots) and all(
            a.get("type") in READ_ACTIONS and _inside(a.get("path") or cwd, cwd, spec.roots) for a in acts)
    return False


def _target(action: str, inp: dict) -> str:
    v = inp.get("command") or inp.get("paths") or inp.get("questions") or inp.get("server") or inp
    return f"{action}: {v if isinstance(v, str) else json.dumps(v, default=str)}"[:500]


def _identity(action: str, method: str, params: dict, items: dict) -> dict:
    """What identifies one action across a resumed thread (where Codex asks again with new item ids)."""
    if action == "command":
        cmd = params.get("command")
        return {"command": " ".join(cmd) if isinstance(cmd, list) else cmd, "cwd": params.get("cwd")}
    if action == "file_change":
        changes = (items.get(params.get("itemId")) or {}).get("changes") or params.get("fileChanges") or []
        paths = sorted(c.get("path", "") for c in changes) if isinstance(changes, list) else sorted(changes)
        return {"paths": paths, "grantRoot": params.get("grantRoot")}
    if action == "permissions":
        return {"permissions": params.get("permissions"), "cwd": params.get("cwd")}
    if action == "user_input":
        return {"questions": [q.get("question", q) if isinstance(q, dict) else q for q in params.get("questions", [])]}
    return {"server": params.get("serverName"), "message": params.get("message")}


def _payload(n) -> dict:
    p = n.payload
    if hasattr(p, "model_dump"):
        return p.model_dump(mode="json", by_alias=True)
    return dict(getattr(p, "params", None) or {})


def _usage(u: dict | None) -> tuple[int, int, int]:
    u = u or {}
    return int(u.get("inputTokens") or 0), int(u.get("outputTokens") or 0), int(u.get("cachedInputTokens") or 0)


class _Norm:
    """App Server notifications -> normalized events; keeps text, thread id, usage and the completed turn."""

    def __init__(self, ev: Events, on_session: Callable[[str], None]):
        self.ev, self.on_session = ev, on_session
        self.session: str | None = None
        self.deltas: list[str] = []
        self.final: list[str] = []
        self.messages: list[str] = []
        self.turn: dict | None = None
        self.tools: list[str] = []
        self.items: dict[str, dict] = {}
        self.meta: dict = {}
        self._base: tuple[int, int, int] | None = None
        self.usage = (0, 0, 0)

    @property
    def tokens(self) -> int:
        return self.usage[0] + self.usage[1]

    def started(self, resp) -> None:
        d = resp.model_dump(mode="json", by_alias=True)
        th = d.get("thread") or {}
        self.session = th.get("id") or "unknown"
        self.meta.update(model=d.get("model"), model_provider=d.get("modelProvider"), cli_version=th.get("cliVersion"),
                         approval_policy=d.get("approvalPolicy"), sandbox=(d.get("sandbox") or {}).get("type"),
                         reasoning_effort=d.get("reasoningEffort"), rollout=th.get("path"))
        self.ev.emit(E.run_started, session_id=self.session, provider_meta=dict(self.meta))
        self.on_session(self.session)

    def feed(self, n) -> None:
        d = _payload(n)
        m = n.method
        if m == "item/agentMessage/delta":
            if d.get("delta"):
                self.deltas.append(d["delta"])
                self.ev.emit(E.text_delta, text=d["delta"])
        elif m in ("item/started", "item/completed"):
            it = d.get("item") or {}
            kind, iid = it.get("type"), it.get("id")
            if iid:
                self.items[iid] = it
            if kind == "agentMessage" and m == "item/completed":
                (self.final if it.get("phase") == "final_answer" else self.messages).append(it.get("text") or "")
            elif kind not in NOT_TOOLS and kind:
                meta = {k: it.get(k) for k in ("command", "cwd", "status", "exitCode", "server", "tool") if
                        it.get(k) is not None}
                if kind == "fileChange":
                    meta["paths"] = [c.get("path") for c in it.get("changes") or []]
                if m == "item/started":
                    self.tools.append(kind)
                    self.ev.emit(E.tool_started, tool_name=kind, tool_call_id=iid, provider_meta=meta)
                else:
                    self.ev.emit(E.tool_result, tool_call_id=iid, provider_meta=meta)
        elif m == "thread/tokenUsage/updated":
            tu = d.get("tokenUsage") or {}
            last, total = _usage(tu.get("last")), _usage(tu.get("total"))
            if self._base is None:  # the thread total before this run (a resumed thread carries its history)
                self._base = tuple(t - x for t, x in zip(total, last))
            self.usage = tuple(max(0, t - b) for t, b in zip(total, self._base))
        elif m == "turn/completed":
            self.turn = d.get("turn") or {}
            self.meta.update(turn_id=self.turn.get("id"), turn_status=self.turn.get("status"),
                             duration_ms=self.turn.get("durationMs"), cached_input_tokens=self.usage[2])
            if self.usage != (0, 0, 0):
                self.ev.emit(E.usage, usage=Usage(input_tokens=self.usage[0], output_tokens=self.usage[1]))

    def text(self) -> str:
        return "\n".join(self.final) if self.final else (self.messages[-1] if self.messages else "".join(self.deltas))


class _Client(CodexClient):
    """The SDK's JSON-RPC client; only process creation is ours: no console window, a working directory, and the
    child joins our kill-on-close job and the ownership registry at once. (`_proc` and the `_start_*` helpers are SDK
    internals: the SDK version is pinned by uv.lock.)"""

    def __init__(self, config: CodexConfig, handler, *, exe: str, layout: Layout, job: ChildJob,
                 path_dirs: tuple[Path, ...]):
        super().__init__(config, approval_handler=handler)
        self._exe, self._layout, self._job, self._dirs = exe, layout, job, path_dirs

    def start(self) -> None:
        if self._proc is not None:
            return
        env = os.environ.copy()
        env.update(self.config.env or {})
        _prepend_path_dirs(env, self._dirs)
        self._proc = subprocess.Popen(
            [self._exe, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", cwd=self.config.cwd, env=env,
            bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._job.adopt(self._layout, self._proc.pid, "provider:codex", Path(self._exe).name)
        self._start_stderr_drain_thread()
        self._start_reader_thread()


class Bound:
    """One execution run bound to its spec; the egress door calls `transmit`."""

    def __init__(self, adapter: CodexAdapter, spec: RunSpec, cancel: threading.Event | None,
                 stop_state: Callable[[], RunState]):
        self.adapter, self.spec, self.cancel, self.stop_state = adapter, spec, cancel, stop_state
        self.provider = PROVIDER
        self.model = spec.model or adapter.s.providers.codex_execution_model or "default"

    def transmit(self, prompt: str, *, max_tokens: int, schema: dict | None = None) -> Reply:
        r = self.adapter.run(replace(self.spec, prompt=prompt, token_cap=max_tokens), self.cancel, self.stop_state)
        return Reply(r.text, r.usage, run=r)


class CodexReasoner:
    """The controller's `Reasoner` (restricted reasoning profile)."""

    def __init__(self, adapter: CodexAdapter):
        self.adapter, self.provider = adapter, PROVIDER
        self.model = adapter.s.providers.codex_reasoning_model or "default"

    def transmit(self, prompt: str, *, max_tokens: int, schema: dict | None = None) -> Reply:
        r = self.adapter.run(RunSpec(kind="reasoning", prompt=prompt, model=self.adapter.s.providers.
                                     codex_reasoning_model or None, depth=1))
        if r.state != RunState.completed:
            raise ProviderFailed(f"codex reasoning run {r.run_id} {r.state.value}: {r.error}")
        return Reply(r.text, r.usage, run=r)


class CodexAdapter:
    provider = PROVIDER
    capabilities = CAPABILITIES

    def __init__(self, s: Settings, layout: Layout, store: Store, *, profiles=None, exe: str | None = None,
                 client_factory: Callable[..., CodexClient] | None = None):
        self.s, self.layout, self.store, self.profiles = s, layout, store, profiles
        self.exe = exe or find_exe(s)
        self.client_factory = client_factory  # unit suite: replays recorded App Server output through the SDK
        self.stopping = False
        self._active: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def diagnose(self) -> Diagnosis:
        return diagnose(self.s)

    def reasoner(self) -> CodexReasoner:
        return CodexReasoner(self)

    def bind(self, spec: RunSpec, cancel: threading.Event | None = None,
             stop_state: Callable[[], RunState] = lambda: RunState.cancelled) -> Bound:
        return Bound(self, spec, cancel, stop_state)

    def grant_tools(self, tools) -> tuple[str, ...]:
        return grant_tools(self.s, tools)

    def active(self) -> list[str]:
        with self._lock:
            return list(self._active)

    def shutdown(self) -> None:
        """Daemon stop / `off`: every active run is cancelled now and recorded `interrupted`."""
        self.stopping = True
        with self._lock:
            for ev in self._active.values():
                ev.set()

    # ----- one run -----

    def run(self, spec: RunSpec, cancel: threading.Event | None = None,
            stop_state: Callable[[], RunState] = lambda: RunState.cancelled,
            sink: Callable | None = None) -> RunResult:
        check_depth(spec, self.s.providers.max_delegation_depth)  # raises DelegationRefused: nothing started
        ev = Events(PROVIDER, spec.run_id, sink)
        p = self.s.providers
        model = spec.model or (p.codex_reasoning_model if spec.kind == "reasoning" else p.codex_execution_model) or None
        self.store.start_run(spec, PROVIDER, model)
        if self.exe is None and self.client_factory is None:
            res = RunResult(spec.run_id, PROVIDER, RunState.failed, error="missing binary: Codex runtime not found")
            ev.emit(E.failed, error=res.error)
            res.events = ev.items
            self.store.finish_run(res)
            return res
        cancel = cancel or threading.Event()
        with self._lock:
            self._active[spec.run_id] = cancel
        if self.stopping:
            cancel.set()
        job = ChildJob()
        try:
            res = self._run(spec, model, cancel, stop_state, ev, job)
        except BaseException as e:  # never an unhandled exception out of a run
            res = RunResult(spec.run_id, PROVIDER, RunState.interrupted, error=f"{type(e).__name__}: {e}")
            ev.emit(E.interrupted, error=res.error)
            res.events = ev.items
            if not isinstance(e, Exception):
                raise
        finally:
            with self._lock:
                self._active.pop(spec.run_id, None)
            job.close()  # the app-server and anything it started die with the job
            registry.prune(self.layout)
        self.store.finish_run(res)
        return res

    def _client(self, spec: RunSpec, cwd: str, handler, job: ChildJob) -> CodexClient:
        cfg = CodexConfig(cwd=cwd, env={DEPTH_ENV: str(spec.depth), PARENT_ENV: spec.run_id},
                          client_name="humanai", client_title="humanai provider adapter")
        if self.client_factory is not None:
            return self.client_factory(cfg, handler)
        return _Client(cfg, handler, exe=self.exe, layout=self.layout, job=job, path_dirs=_path_dirs(self.s))

    def _memory_server(self, spec: RunSpec) -> dict:
        """MCP memory access for the worker, through the normal bridge with a worker profile; only memory tools
        are exposed and pre-approved (recursion guard: no cognition tools)."""
        if self.profiles is None or not spec.namespace:
            return {}
        from humanai.mcp.register import bridge_argv
        argv = bridge_argv(self.layout, str(worker_profile(self.profiles, spec.namespace, spec.scopes).profile_id))
        return {self.s.mcp.server_name: {"command": argv[0], "args": argv[1:], "enabled_tools": list(MEMORY_TOOLS),
                                         "default_tools_approval_mode": "approve"}}

    def _params(self, spec: RunSpec, model: str | None, cwd: str, client: CodexClient) -> dict:
        p = self.s.providers
        reasoning = spec.kind == "reasoning"
        cfg = client.request("config/read", {"cwd": cwd}, response_model=ConfigReadResponse)
        configured = (cfg.config.model_dump(mode="json", by_alias=True).get("mcp_servers") or {})
        servers = {n: {"command": "disabled", "enabled": False} for n in configured}  # the operator's, all off
        if not reasoning:
            servers.update(self._memory_server(spec))
        config = {"features": {f: False for f in (p.codex_reasoning_features_off if reasoning else
                                                  p.codex_execution_features_off)},
                  "mcp_servers": servers, "web_search": "disabled"}
        out = {"cwd": cwd, "approvalPolicy": "untrusted", "config": config, "model": model}
        if reasoning:
            out.update(sandbox="read-only", baseInstructions=REASONING_SYSTEM)
        else:
            out["sandbox"] = "workspace-write" if "edit" in spec.allowed_tools else "read-only"
            config["sandbox_workspace_write"] = {"writable_roots": [r for r in spec.roots if r != spec.cwd],
                                                 "network_access": False}
        return {k: v for k, v in out.items() if v is not None}

    def _check_servers(self, client: CodexClient, thread_id: str, spec: RunSpec) -> str | None:
        """Fail closed: after thread start only our memory server (execution runs) may be active."""
        ours = set(self._memory_server(spec)) if spec.kind != "reasoning" else set()
        cursor, active = None, []
        while True:
            r = client.request("mcpServerStatus/list", {"threadId": thread_id, "detail": "toolsAndAuthOnly",
                                                        **({"cursor": cursor} if cursor else {})},
                               response_model=ListMcpServerStatusResponse)
            for st in r.model_dump(mode="json", by_alias=True)["data"]:
                if st["name"] not in ours and (st.get("runtimeStatus") != "disabled" or st.get("tools")):
                    active.append(st["name"])
            cursor = r.next_cursor
            if not cursor:
                return f"MCP servers still active despite being disabled: {active}" if active else None

    def _run(self, spec: RunSpec, model: str | None, cancel: threading.Event, stop_state: Callable[[], RunState],
             ev: Events, job: ChildJob) -> RunResult:
        p = self.s.providers
        norm = _Norm(ev, lambda sid: self.store.set_session(spec.run_id, sid))
        pending, refused, stopped = [], [], []
        seen: dict[str, dict] = {}  # thread items by id, as the reader thread routed them
        reasoning = spec.kind == "reasoning"
        if reasoning:
            cwd = self.layout.root / "providers" / "reasoning"  # an empty directory: nothing to read
            cwd.mkdir(parents=True, exist_ok=True)
            cwd = str(cwd)
        else:
            cwd = spec.cwd

        def handler(method: str, params: dict | None) -> dict:
            """Runs on the SDK's reader thread: answers one server request; never blocks, never raises."""
            params = params or {}
            if method in APPROVALS:
                action, stop, decline, accept = APPROVALS[method]
                kind = RequestKind.approval
            elif method in INPUTS:
                action, stop = INPUTS[method]
                decline, accept, kind = stop, None, RequestKind.input
            else:
                return {}  # no dynamic tools, token refresh or attestation are offered: an empty answer fails it
            if reasoning:
                refused.append(method)
                return stop
            if accept is not None and granted(action, params, seen, spec):
                return accept
            inp = _identity(action, method, params, seen)
            key = action_key(action, inp)
            if key in spec.decisions:
                ok, _ = spec.decisions[key]
                if ok and accept is not None:
                    return accept
                if ok and action == "permissions":
                    return {"permissions": params.get("permissions") or {}, "scope": "turn"}
                return decline
            if pending:  # already waiting for a decision: nothing else runs in this run
                return stop
            req = self.store.add_request(kind, action, _target(action, inp), spec.run_id, task_id=spec.task_id,
                                         session_id=norm.session, key=key, tool_input=inp,
                                         expiry_seconds=p.approval_expiry_minutes * 60)
            pending.append(req)
            ev.emit(E.input_required if kind == RequestKind.input else E.approval_required, request=req,
                    tool_name=action, tool_call_id=params.get("itemId"))
            return stop

        err_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL)
        client = self._client(spec, cwd, handler, job)
        route = client._router.route_notification  # SDK internal (pinned by uv.lock)

        def tap(n) -> None:
            """Reader thread: keep item details (a file change's paths) before the server request that refers to
            them arrives; the main thread may not have consumed the item notification yet."""
            if n.method in ("item/started", "item/completed"):
                it = _payload(n).get("item") or {}
                if it.get("id"):
                    seen[it["id"]] = it
            route(n)
        client._router.route_notification = tap
        timeout = min(spec.timeout or p.run_timeout_seconds, p.run_timeout_seconds)
        done = threading.Event()

        def unblock() -> None:
            """The SDK fails waiting calls only once, when its reader thread exits; a call made after that (the
            reader died on a malformed line while the runtime lives on) would wait forever. Fail it too."""
            reader = getattr(client, "_reader_thread", None)
            if reader is not None and not reader.is_alive():
                client._router.fail_all(TransportClosedError("the runtime's output stream ended or broke"))

        def watch():
            deadline = time.monotonic() + timeout
            while not done.wait(p.cancel_poll_seconds):
                unblock()
                if cancel.is_set():
                    st = RunState.interrupted if self.stopping else stop_state()
                    stopped.append((st, "stopped by service shutdown" if self.stopping else f"{st.value} by request"))
                elif time.monotonic() >= deadline:
                    stopped.append((RunState.interrupted, f"timeout after {timeout:g}s"))
                elif spec.token_cap is not None and norm.tokens > spec.token_cap:
                    stopped.append((RunState.failed, f"budget exceeded: run used {norm.tokens} tokens > reservation "
                                                     f"{spec.token_cap}"))
                if stopped or (pending and pending[0].kind == RequestKind.input):  # an answered input request
                    client.close()  # does not end the turn by itself; closing does (the session stays resumable)
                    while not done.wait(p.cancel_poll_seconds):
                        unblock()
                    return

        crashed: str | None = None
        violation: str | None = None
        watcher = threading.Thread(target=watch, name=f"codex-watch-{spec.run_id[:8]}", daemon=True)
        try:
            client.start()
            watcher.start()
            init = client.initialize()
            norm.meta["runtime"] = (init.serverInfo.version if init.serverInfo else None) or client._runtime_version
            params = self._params(spec, model, cwd, client)
            if spec.resume:
                t = client.thread_resume(spec.resume, params)
            else:
                t = client.thread_start({**params, "serviceName": SERVICE_NAME})
            norm.started(t)
            violation = self._check_servers(client, norm.session, spec)
            if violation is None:
                tp = {"effort": p.codex_reasoning_effort} if reasoning and p.codex_reasoning_effort else {}
                prompt = f"{RESUME_NOTE}\n\n{spec.prompt}" if spec.resume and spec.decisions else spec.prompt
                turn = client.turn_start(norm.session, prompt, tp).turn.id
                while True:
                    n = client.next_turn_notification(turn)
                    norm.feed(n)
                    if n.method == "turn/completed":
                        break
        except Exception as e:  # SDK/transport errors, malformed JSON, the runtime exiting: classified below
            stderr = getattr(client, "_stderr_lines", None)
            err_tail.extend(list(stderr or [])[-STDERR_TAIL:])
            crashed = (f"{type(e).__name__}: {e}" + (f" | stderr: {' / '.join(err_tail)}" if err_tail else ""))[:1000]
        finally:
            done.set()
            client.close()
            if watcher.is_alive():
                watcher.join(timeout=5)

        turn = norm.turn
        res = RunResult(spec.run_id, PROVIDER, RunState.interrupted, session_id=norm.session, text=norm.text(),
                        usage=Usage(input_tokens=norm.usage[0], output_tokens=norm.usage[1])
                        if norm.usage != (0, 0, 0) else None, meta=norm.meta)
        if reasoning and (norm.tools or refused):
            violation = f"reasoning run used or requested tools: {norm.tools or refused}"
        if stopped:
            res.state, res.error = stopped[0]
        elif pending:
            res.request = pending[0]
            res.state = RunState.waiting_for_input if pending[0].kind == RequestKind.input else \
                RunState.waiting_for_approval
        elif violation is not None:
            res.state, res.error = RunState.failed, violation
        elif crashed is not None:
            res.state, res.error = RunState.interrupted, crashed
        elif turn is None:
            res.state, res.error = RunState.interrupted, "the stream ended before turn/completed (cut off or the " \
                                                         "runtime exited); outcome uncertain"
        elif turn.get("status") == "completed" and not turn.get("error"):
            res.state = RunState.completed
        elif turn.get("status") == "failed" or turn.get("error"):
            res.state = RunState.failed
            res.error = f"turn failed: {(turn.get('error') or {}).get('message') or turn.get('status')}"
        else:
            res.state, res.error = RunState.interrupted, f"turn ended {turn.get('status')}"
        if res.state == RunState.completed:
            ev.emit(E.completed, session_id=res.session_id)
        elif res.state == RunState.cancelled:
            ev.emit(E.cancelled, error=res.error)
        elif res.state in (RunState.failed, RunState.interrupted):
            ev.emit(E.failed if res.state == RunState.failed else E.interrupted, error=res.error or res.state.value)
        res.events = ev.items
        return res
