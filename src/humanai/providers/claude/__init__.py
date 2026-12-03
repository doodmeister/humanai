"""Claude adapter (SPEC 9) on the official Claude Agent SDK, driving the installed native `claude` CLI.

Two profiles. Reasoning: no tools at all (`--tools ""`), one turn, our own system prompt, no user/project settings,
no MCP servers. Execution: the run's working directory and granted roots, pre-approved tools limited to
`[providers] claude_grantable_tools`, MCP memory access through a worker profile (memory yes, new orchestrator jobs
no), no user/project settings (their allow rules would widen the grant); any other tool call reaches `can_use_tool`,
which persists a pending approval/input request and stops the run before the action executes.

The SDK's CLI child is put into a kill-on-close job and the ownership registry (`off` can stop it), cancellation
and a hard timeout are polled, usage stops a run at its budget reservation, and anything short of a complete
result message (a cut stream, malformed JSON, a crash) ends `interrupted`/`failed`, never `completed`.
Nothing here sends on its own: `transmit` is reached only through the egress door.
"""
from __future__ import annotations

import collections
import json
import os
import shutil
import subprocess
import threading
import warnings
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import anyio
import asyncio
from claude_agent_sdk import __version__ as SDK_VERSION
from claude_agent_sdk import (AssistantMessage, CanUseToolShadowedWarning, ClaudeAgentOptions, ClaudeSDKClient,
                              HookMatcher, PermissionResultAllow, PermissionResultDeny, ResultMessage, SystemMessage,
                              TextBlock, ToolResultBlock, ToolUseBlock, UserMessage)
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from humanai.cognition.egress import ProviderFailed, Reply
from humanai.contracts import ProviderEventType as E
from humanai.contracts import RequestKind, RunState, Usage
from humanai.lifecycle import registry
from humanai.lifecycle.procs import ChildJob
from humanai.providers.base import (DEPTH_ENV, PARENT_ENV, WORKER_ROLE, Capabilities, Diagnosis, Events, RunResult,
                                    RunSpec, Store, action_key, check_depth)
from humanai.settings import Layout, Settings

PROVIDER = "claude"
STDERR_TAIL = 20  # CLI stderr lines kept for a crash diagnosis
WAIT_MESSAGE = "This action needs a human decision; the run stops here until then."
INPUT_TOOLS = {"AskUserQuestion"}  # a question to the user is an input request, not an approval
MEMORY_TOOLS = ("context_get", "memory_search", "memory_get", "experience_record", "memory_correct", "outcome_record",
                "goal_status")  # a worker may read/write memory in its profile's scope without asking
AUTH_FIELDS = ("loggedIn", "authMethod", "apiProvider", "subscriptionType")  # never emails, org names or tokens
REASONING_SYSTEM = ("You are the reasoning component of a local assistant. You have no tools: answer from the text "
                    "you are given only, concisely, and follow any output format it asks for exactly.")
CAPABILITIES = Capabilities(
    provider=PROVIDER, reasoning=True, execution=True, streaming=True, approvals=True, input_requests=True,
    cancellation=True, resume=True, usage=True, structured_output=True,
    limitations=("an approval/input request suspends the run; the human decision is applied by resuming the "
                 "provider session with exactly that action allowed or denied",
                 "structured output is validated by the controller (schema + bounded repair turns)",
                 "usage counts input + cache-creation + output tokens; cache reads are reported in run meta"))


PATH_KEYS = ("file_path", "path", "notebook_path")
# Granted tools are pre-approved by an allow rule; the PreToolUse hook below sends every other call (and any granted
# call outside the granted roots) to can_use_tool, so the SDK's shadowing warning does not apply here.
warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)


class GrantDenied(Exception):
    pass


def find_exe(s: Settings) -> str | None:
    cfg = s.providers.claude_exe
    if cfg:
        return cfg if Path(cfg).is_file() else None
    return shutil.which("claude")


def diagnose(s: Settings) -> Diagnosis:
    """Native executable, version and auth state from the CLI's own documented commands (one bounded attempt
    each, SPEC 2.1). Token files are never read."""
    exe = find_exe(s)
    if exe is None:
        return Diagnosis(PROVIDER, False, detail="missing binary: `claude` not found" + (
            f" at {s.providers.claude_exe}" if s.providers.claude_exe else " on PATH"),
            action="install Claude Code (https://code.claude.com) or set [providers] claude_exe")
    t = s.providers.diagnose_timeout_seconds
    try:
        v = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=t, stdin=subprocess.DEVNULL)
        a = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, timeout=t,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Diagnosis(PROVIDER, False, exe, detail=f"`claude` did not answer: {type(e).__name__}: {e}")
    version = (v.stdout or v.stderr).strip().split(" ")[0] or None
    try:
        auth = {k: x for k, x in json.loads(a.stdout).items() if k in AUTH_FIELDS}
    except ValueError:
        auth = {}
    if not auth.get("loggedIn"):
        return Diagnosis(PROVIDER, False, exe, version, auth, detail="missing credential: Claude Code is not logged in",
                         action="run `claude auth login` yourself (the service never asks for or reads secrets)")
    return Diagnosis(PROVIDER, True, exe, version, auth, detail=f"claude {version}, auth {auth.get('authMethod')}")


def grant_tools(s: Settings, tools) -> tuple[str, ...]:
    """A run's pre-approved tools may only narrow `[providers] claude_grantable_tools` (whole tool names)."""
    extra = [t for t in tools if t not in s.providers.claude_grantable_tools]
    if extra:
        raise GrantDenied(f"tools {extra} are not grantable ([providers] claude_grantable_tools); they need a human "
                          "approval at run time")
    return tuple(tools)


def worker_profile(profiles, namespace: str, scopes: tuple[str, ...]):
    """The MCP profile a delegated worker's memory bridge uses: the task's namespace/scopes, role `worker`."""
    from humanai.contracts import ClientKind, Scope
    label = f"worker:{namespace}:{','.join(sorted(scopes))}"
    for p, lab in profiles.list():
        if lab == label and p.revoked_at is None and profiles.token_file(p.profile_id).exists():
            return p
    p, _ = profiles.create(ClientKind.claude_code, namespace, [Scope(x) for x in scopes] or list(Scope), [WORKER_ROLE],
                           label=label)
    return p


def _inside(inp: dict, cwd: str | None, roots: tuple[str, ...]) -> bool:
    for k in PATH_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v:
            f = os.path.normcase(os.path.realpath(os.path.join(cwd or "", v)))
            if not any(f == r or f.startswith(r.rstrip(os.sep) + os.sep)
                       for r in (os.path.normcase(os.path.realpath(x)) for x in roots)):
                return False
    return True


def _tokens(u: dict | None) -> int:
    u = u or {}
    return int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) + \
        int(u.get("output_tokens") or 0)


def _usage(u: dict | None, usd: float | None) -> Usage | None:
    if not u:
        return None
    return Usage(input_tokens=int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0),
                 output_tokens=int(u.get("output_tokens") or 0), usd=usd)


def _target(name: str, inp: dict) -> str:
    for k in ("command", "file_path", "path", "url", "pattern"):
        if isinstance(inp.get(k), str):
            return f"{name}: {inp[k]}"[:500]
    if name in INPUT_TOOLS:
        qs = inp.get("questions") or []
        return "; ".join(str(q.get("question", q)) for q in qs)[:500] if isinstance(qs, list) and qs else name
    return f"{name}: {json.dumps(inp, default=str)}"[:500]


class _Transport(SubprocessCLITransport):
    """The SDK's own subprocess transport; once it has started the CLI, the child joins our kill-on-close job and
    the ownership registry. (`_process`/`_cli_path` are SDK internals: the SDK version is pinned by uv.lock.)"""

    def __init__(self, *, layout: Layout, job: ChildJob, **kw):
        super().__init__(**kw)
        self._layout, self._job, self.pid = layout, job, None

    async def connect(self) -> None:
        await super().connect()
        if self._process is not None and self.pid is None:
            self.pid = self._process.pid
            self._job.adopt(self._layout, self.pid, "provider:claude", Path(str(self._cli_path)).name)


class _Norm:
    """SDK messages -> normalized events; keeps text, session id, usage and the result message."""

    def __init__(self, ev: Events, on_session: Callable[[str], None]):
        self.ev, self.on_session = ev, on_session
        self.session: str | None = None
        self.text: list[str] = []
        self.result: ResultMessage | None = None
        self.tokens = 0
        self.error: str | None = None
        self.meta: dict = {}
        self._seen: set[str] = set()

    def feed(self, m) -> None:
        if isinstance(m, SystemMessage):
            if m.subtype == "init" and self.session is None:
                d = m.data
                self.session = d.get("session_id") or "unknown"
                self.meta.update({k: d.get(k) for k in ("model", "claude_code_version", "permissionMode",
                                                         "apiKeySource")})
                self.meta["tools"] = d.get("tools")
                self.ev.emit(E.run_started, session_id=self.session, provider_meta=dict(self.meta))
                self.on_session(self.session)
        elif isinstance(m, AssistantMessage):
            if m.error:
                self.error = f"assistant error: {m.error}"
            if m.usage and (m.message_id or id(m)) not in self._seen:  # one API message spans several SDK messages
                self._seen.add(m.message_id or id(m))
                self.tokens += _tokens(m.usage)
            for b in m.content:
                if isinstance(b, TextBlock) and b.text:
                    self.text.append(b.text)
                    self.ev.emit(E.text_delta, text=b.text)
                elif isinstance(b, ToolUseBlock):
                    self.ev.emit(E.tool_started, tool_name=b.name, tool_call_id=b.id, provider_meta={"input": b.input})
        elif isinstance(m, UserMessage) and isinstance(m.content, list):
            for b in m.content:
                if isinstance(b, ToolResultBlock):
                    self.ev.emit(E.tool_result, tool_call_id=b.tool_use_id, provider_meta={"is_error": bool(b.is_error)})
        elif isinstance(m, ResultMessage):
            self.result = m
            self.session = self.session or m.session_id
            u = _usage(m.usage, m.total_cost_usd)
            self.meta.update(result_subtype=m.subtype, num_turns=m.num_turns, duration_ms=m.duration_ms,
                             cache_read_tokens=(m.usage or {}).get("cache_read_input_tokens"),
                             permission_denials=len(m.permission_denials or []))
            if u is not None:
                self.ev.emit(E.usage, usage=u)


class Bound:
    """One execution run bound to its spec; the egress door calls `transmit`."""

    def __init__(self, adapter: ClaudeAdapter, spec: RunSpec, cancel: threading.Event | None,
                 stop_state: Callable[[], RunState]):
        self.adapter, self.spec, self.cancel, self.stop_state = adapter, spec, cancel, stop_state
        self.provider = PROVIDER
        self.model = spec.model or adapter.s.providers.claude_execution_model or "default"

    def transmit(self, prompt: str, *, max_tokens: int, schema: dict | None = None) -> Reply:
        r = self.adapter.run(replace(self.spec, prompt=prompt, token_cap=max_tokens), self.cancel, self.stop_state)
        return Reply(r.text, r.usage, run=r)


class ClaudeReasoner:
    """The controller's `Reasoner` (restricted reasoning profile)."""

    def __init__(self, adapter: ClaudeAdapter):
        self.adapter, self.provider = adapter, PROVIDER
        self.model = adapter.s.providers.claude_reasoning_model or "default"

    def transmit(self, prompt: str, *, max_tokens: int, schema: dict | None = None) -> Reply:
        r = self.adapter.run(RunSpec(kind="reasoning", prompt=prompt, model=self.adapter.s.providers.
                                     claude_reasoning_model or None, depth=1))
        if r.state != RunState.completed:
            raise ProviderFailed(f"claude reasoning run {r.run_id} {r.state.value}: {r.error}")
        return Reply(r.text, r.usage, run=r)


class ClaudeAdapter:
    provider = PROVIDER
    capabilities = CAPABILITIES

    def __init__(self, s: Settings, layout: Layout, store: Store, *, profiles=None, exe: str | None = None,
                 transport_factory: Callable[..., SubprocessCLITransport] | None = None):
        self.s, self.layout, self.store, self.profiles = s, layout, store, profiles
        self.exe = exe or find_exe(s)
        self.transport_factory = transport_factory  # unit suite: replays recorded CLI output through the SDK
        self.stopping = False
        self._active: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def diagnose(self) -> Diagnosis:
        return diagnose(self.s)

    def reasoner(self) -> ClaudeReasoner:
        return ClaudeReasoner(self)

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
        model = spec.model or (self.s.providers.claude_reasoning_model if spec.kind == "reasoning"
                               else self.s.providers.claude_execution_model) or None
        self.store.start_run(spec, PROVIDER, model)
        if self.exe is None and self.transport_factory is None:
            res = RunResult(spec.run_id, PROVIDER, RunState.failed, error="missing binary: `claude` not found")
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
            res = asyncio.run_coroutine_threadsafe(self._arun(spec, cancel, stop_state, ev, job), self._runner()).result()
        except BaseException as e:  # never an unhandled exception out of a run
            res = RunResult(spec.run_id, PROVIDER, RunState.interrupted, error=f"{type(e).__name__}: {e}")
            ev.emit(E.interrupted, error=res.error)
            res.events = ev.items
            if not isinstance(e, Exception):
                raise
        finally:
            with self._lock:
                self._active.pop(spec.run_id, None)
            job.close()  # anything the CLI left behind dies with the job
            registry.prune(self.layout)
        self.store.finish_run(res)
        return res

    def _runner(self) -> asyncio.AbstractEventLoop:
        """One event loop thread for all of this adapter's runs. (A loop per run builds a loopback socketpair each
        time on Windows; thousands of them in a row were seen to block in `accept`, outside any timeout.)"""
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, name="claude-adapter", daemon=True).start()
            return self._loop

    def _options(self, spec: RunSpec, can_use, gate, stderr: Callable[[str], None]) -> ClaudeAgentOptions:
        p = self.s.providers
        common = dict(cli_path=self.exe, setting_sources=[], can_use_tool=can_use, resume=spec.resume, env={DEPTH_ENV: str(spec.depth), PARENT_ENV: spec.run_id}, stderr=stderr,
                      strict_mcp_config=True)
        if spec.kind == "reasoning":
            cwd = self.layout.root / "providers" / "reasoning"  # an empty directory: nothing to read
            cwd.mkdir(parents=True, exist_ok=True)
            return ClaudeAgentOptions(**common, cwd=str(cwd), tools=[], mcp_servers={}, system_prompt=REASONING_SYSTEM,
                                      max_turns=p.reasoning_max_turns, model=spec.model or p.claude_reasoning_model
                                      or None)
        return ClaudeAgentOptions(**common, cwd=spec.cwd, add_dirs=[r for r in spec.roots if r != spec.cwd],
                                  allowed_tools=sorted(self._granted(spec)), disallowed_tools=list(p.worker_denied_tools),
                                  mcp_servers=self._memory_server(spec), permission_mode="default",
                                  hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[gate])]},
                                  max_turns=spec.max_turns or p.execution_max_turns,
                                  model=spec.model or p.claude_execution_model or None)

    def _granted(self, spec: RunSpec) -> set[str]:
        out = set(spec.allowed_tools)
        if self.profiles is not None and spec.namespace:
            out |= {f"mcp__{self.s.mcp.server_name}__{t}" for t in MEMORY_TOOLS}
        return out

    def _memory_server(self, spec: RunSpec) -> dict:
        """MCP memory access for the worker, through the normal bridge with a worker profile."""
        if self.profiles is None or not spec.namespace:
            return {}
        from humanai.mcp.register import bridge_argv
        argv = bridge_argv(self.layout, str(worker_profile(self.profiles, spec.namespace, spec.scopes).profile_id))
        return {self.s.mcp.server_name: {"type": "stdio", "command": argv[0], "args": argv[1:]}}

    async def _arun(self, spec: RunSpec, cancel: threading.Event, stop_state: Callable[[], RunState], ev: Events,
                    job: ChildJob) -> RunResult:
        p = self.s.providers
        norm = _Norm(ev, lambda sid: self.store.set_session(spec.run_id, sid))
        pending = []
        granted = self._granted(spec)

        def decide(name: str, inp: dict, call_id: str | None) -> tuple[str, str]:
            """allow | deny | wait. `wait` persists a request: the action does not run, the run stops."""
            key = action_key(name, inp)
            if key in spec.decisions:
                ok, msg = spec.decisions[key]
                return ("allow", "") if ok else ("deny", msg)
            if spec.kind == "reasoning":
                return "deny", "reasoning runs have no tools"
            if pending:  # already waiting for a decision: nothing else runs in this run
                return "deny", WAIT_MESSAGE
            kind = RequestKind.input if name in INPUT_TOOLS else RequestKind.approval
            req = self.store.add_request(kind, name, _target(name, inp), spec.run_id, task_id=spec.task_id,
                                         session_id=norm.session, key=key, tool_input=inp,
                                         expiry_seconds=p.approval_expiry_minutes * 60)
            pending.append(req)
            ev.emit(E.input_required if kind == RequestKind.input else E.approval_required, request=req,
                    tool_name=name, tool_call_id=call_id)
            return "wait", WAIT_MESSAGE

        async def can_use(name: str, inp: dict, ctx):
            d, msg = decide(name, inp, getattr(ctx, "tool_use_id", None))
            return PermissionResultAllow() if d == "allow" else PermissionResultDeny(message=msg,
                                                                                    interrupt=bool(pending))

        async def gate(inp: dict, tool_use_id, ctx) -> dict:
            """Fail-closed: only the grant (inside the granted roots) is pre-approved; every other call, including
            Claude Code's own read-only shortcuts, is decided here and denied unless a human approved it."""
            name, ti = inp.get("tool_name"), inp.get("tool_input") or {}
            if name in granted and _inside(ti, spec.cwd, spec.roots):
                return {}
            d, msg = decide(name, ti, tool_use_id)
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                          "permissionDecision": "allow" if d == "allow" else "deny",
                                          "permissionDecisionReason": msg or "approved by the user"}}
            if pending:
                out.update(continue_=False, stopReason=WAIT_MESSAGE)
            return out

        err_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL)
        opts = self._options(spec, can_use, gate, err_tail.append)
        make = self.transport_factory or (lambda **kw: _Transport(layout=self.layout, job=job, **kw))
        timeout = min(spec.timeout or p.run_timeout_seconds, p.run_timeout_seconds)
        stopped: list[tuple[RunState, str]] = []
        crashed: str | None = None
        try:
            # can_use_tool needs the CLI's permission prompts routed over the control protocol. The SDK sets this
            # only on transports it builds itself; without it a headless CLI RUNS an "ask" decision (decisions #31).
            tr = make(prompt="", options=replace(opts, permission_prompt_tool_name="stdio"))
            async with ClaudeSDKClient(opts, transport=tr) as client:
                async with anyio.create_task_group() as tg:
                    async def watch():
                        deadline = anyio.current_time() + timeout
                        while True:
                            await anyio.sleep(p.cancel_poll_seconds)
                            if cancel.is_set():
                                st = RunState.interrupted if self.stopping else stop_state()
                                stopped.append((st, "stopped by service shutdown" if self.stopping else
                                                f"{st.value} by request"))
                            elif anyio.current_time() >= deadline:
                                stopped.append((RunState.interrupted, f"timeout after {timeout:g}s"))
                            elif spec.token_cap is not None and norm.tokens > spec.token_cap:
                                stopped.append((RunState.failed, f"budget exceeded: run used {norm.tokens} tokens > "
                                                                 f"reservation {spec.token_cap}"))
                            if stopped:
                                tg.cancel_scope.cancel()
                                return

                    tg.start_soon(watch)
                    await client.query(spec.prompt)
                    async for m in client.receive_response():
                        norm.feed(m)
                    tg.cancel_scope.cancel()
        except Exception as e:  # SDK/transport errors, malformed JSON, CLI exit: classified below
            leaf = e
            while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
                leaf = leaf.exceptions[0]
            crashed = (f"{type(leaf).__name__}: {leaf}" + (f" | stderr: {' / '.join(err_tail)}" if err_tail else
                                                           ""))[:1000]

        r = norm.result
        res = RunResult(spec.run_id, PROVIDER, RunState.interrupted, session_id=norm.session,
                        text=(r.result if r is not None and r.result else "".join(norm.text)),
                        usage=_usage(r.usage, r.total_cost_usd) if r is not None else
                        (Usage(input_tokens=norm.tokens, output_tokens=0) if norm.tokens else None),
                        structured=r.structured_output if r is not None else None, meta=norm.meta)
        if stopped:
            res.state, res.error = stopped[0]
        elif pending:
            res.request = pending[0]
            res.state = RunState.waiting_for_input if pending[0].kind == RequestKind.input else \
                RunState.waiting_for_approval
        elif crashed is not None:
            res.state, res.error = RunState.interrupted, crashed
        elif r is None:
            res.state, res.error = RunState.interrupted, "the stream ended before a result message (cut off or the " \
                                                         "CLI exited); outcome uncertain"
        elif r.is_error or r.subtype != "success" or norm.error:
            res.state = RunState.failed
            res.error = norm.error or f"{r.subtype}: {'; '.join(r.errors or []) or (r.result or '')[:500]}"
        else:
            res.state = RunState.completed
        if res.state == RunState.completed:
            ev.emit(E.completed, session_id=res.session_id)
        elif res.state == RunState.cancelled:
            ev.emit(E.cancelled, error=res.error)
        elif res.state in (RunState.failed, RunState.interrupted):
            ev.emit(E.failed if res.state == RunState.failed else E.interrupted, error=res.error or res.state.value)
        res.events = ev.items
        return res

