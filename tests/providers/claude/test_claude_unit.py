"""WP-13 unit (labeled): normalization, truncation/malformed streams, approval/expiry/decline, roles, depth, profiles.

Recorded real Claude Code streams (`streams/*.jsonl`, made by `record.py`) are replayed through the SDK's OWN
subprocess transport (line framing, JSON parsing, read loop), control protocol and message parser; only the OS
process is replaced by the recorded stdout. Real SQLite stores, real controller, real egress door.
"""
import ast
import json
import time
import uuid
from pathlib import Path

import anyio
import pytest
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from humanai.cognition import Controller, stimulus
from humanai.contracts import ProviderEventType as E
from humanai.contracts import RequestStatus, RunState, Scope, StimulusKind, TaskState
from humanai.ledger import Ledger
from humanai.providers.base import DelegationRefused, RequestError, RunSpec, Store, action_key
from humanai.providers.claude import ClaudeAdapter, GrantDenied, grant_tools
from humanai.settings import load

pytestmark = pytest.mark.unit
STREAMS = Path(__file__).with_name("streams")
SRC = Path(__file__).resolve().parents[3] / "src" / "humanai"
OWNER = "test-owner"


def stream(name: str) -> str:
    return (STREAMS / f"{name}.jsonl").read_text(encoding="utf-8")


def recorded_cwd(data: str) -> str:
    for line in data.splitlines():
        d = json.loads(line)
        if d.get("subtype") == "init":
            return d["cwd"]
    raise AssertionError("no init message")


class _Proc:
    def __init__(self, code: int):
        self.code, self.returncode, self.pid = code, None, 0

    async def wait(self) -> int:
        self.returncode = self.code
        return self.code

    def terminate(self) -> None:
        self.returncode = self.code

    kill = terminate


class Replay(SubprocessCLITransport):
    """The SDK's subprocess transport with the process replaced by recorded stdout. It answers the SDK's
    `initialize` control request (whose id is random) and records everything the SDK writes."""

    def __init__(self, data: str, *, exit_code: int = 0, chunk: int = 4096, **kw):
        super().__init__(**kw)
        self.data, self.exit_code, self.chunk = data, exit_code, chunk
        self.writes: list[dict] = []
        self._init, self._init_line = anyio.Event(), ""

    async def connect(self) -> None:
        self._process, self._stdout_stream, self._ready = _Proc(self.exit_code), self._out(), True

    async def _out(self):
        await self._init.wait()
        yield self._init_line
        for i in range(0, len(self.data), self.chunk):
            yield self.data[i:i + self.chunk]

    async def write(self, data: str) -> None:
        m = json.loads(data)
        self.writes.append(m)
        if m.get("type") == "control_request" and m["request"].get("subtype") == "initialize":
            self._init_line = json.dumps({"type": "control_response", "response": {
                "subtype": "success", "request_id": m["request_id"], "response": {}}}) + "\n"
            self._init.set()

    async def end_input(self) -> None:
        pass

    async def close(self) -> None:
        self._ready = False


@pytest.fixture
def env(tmp_path):
    s, layout = load(tmp_path)
    return s, layout, Store(tmp_path / "ops.sqlite3")


def adapter(env, data: str, exit_code: int = 0, sink: list | None = None) -> ClaudeAdapter:
    s, layout, store = env

    def make(**kw):
        t = Replay(data, exit_code=exit_code, **kw)
        if sink is not None:
            sink.append(t)
        return t
    return ClaudeAdapter(s, layout, store, transport_factory=make)


def spec_for(name: str, data: str, **kw) -> RunSpec:
    if name == "reasoning":
        return RunSpec(kind="reasoning", prompt="p", **kw)
    cwd = recorded_cwd(data)  # granted tools in the recording were used inside this directory
    return RunSpec(kind="execution", prompt="p", cwd=cwd, roots=(cwd,), allowed_tools=("Write", "Read"),
                   task_id=kw.pop("task_id", "t"), **kw)


def result_span(data: str) -> tuple[int, int]:
    """Start offset of the result message line and the offset just past its complete JSON (no trailing newline
    needed: the SDK parses a complete final line)."""
    i = 0
    for line in data.splitlines(keepends=True):
        if json.loads(line).get("type") == "result":
            return i, i + len(line.rstrip("\n"))
        i += len(line)
    raise AssertionError("no result message")


# ---------------- normalization ----------------

def test_reasoning_stream_normalizes(env):
    data = stream("reasoning")
    r = adapter(env, data).run(spec_for("reasoning", data))
    assert r.state == RunState.completed and r.error is None
    assert [e.type for e in r.events] == [E.run_started, E.text_delta, E.usage, E.completed]
    assert [e.seq for e in r.events] == list(range(4)) and r.text.strip() == "5"
    assert r.session_id and r.events[0].session_id == r.session_id
    assert r.usage.input_tokens > 0 and r.usage.output_tokens > 0 and r.usage.usd > 0
    row = env[2].run(r.run_id)
    assert row["state"] == "completed" and row["session_id"] == r.session_id and json.loads(row["usage"])
    assert r.events[0].provider_meta["tools"] == []  # the reasoning profile had no tools


def test_execution_stream_normalizes_tools(env):
    data = stream("execution")
    r = adapter(env, data).run(spec_for("execution", data))
    assert r.state == RunState.completed, r.error
    types = [e.type for e in r.events]
    assert types[0] == E.run_started and types[-2:] == [E.usage, E.completed]
    started = [e for e in r.events if e.type == E.tool_started]
    results = [e for e in r.events if e.type == E.tool_result]
    assert [e.tool_name for e in started] == ["Write", "Read"]
    assert {e.tool_call_id for e in results} == {e.tool_call_id for e in started}
    assert env[2].pending() == []  # granted tools inside the granted root needed no approval


def test_failed_result_is_failed_not_completed(env):
    data = stream("max_turns")
    r = adapter(env, data).run(spec_for("max_turns", data))
    assert r.state == RunState.failed and "error_max_turns" in r.error
    assert r.events[-1].type == E.failed


def test_approval_request_persisted_and_run_stops(env):
    data, sink = stream("approval"), []
    r = adapter(env, data, sink=sink).run(spec_for("approval", data, task_id="task-1"))
    assert r.state == RunState.waiting_for_approval and r.request is not None
    q = env[2].pending("task-1")
    assert len(q) == 1 and q[0]["action"] == "PowerShell" and "dir" in q[0]["target"]
    assert q[0]["session_id"] == r.session_id and q[0]["run_id"] == r.run_id
    ev = [e for e in r.events if e.type == E.approval_required]
    assert len(ev) == 1 and str(ev[0].request.id) == q[0]["id"]
    # the gate denied the call and stopped the run: nothing executed
    hook = [w for w in sink[0].writes if w.get("type") == "control_response"
            and "hookSpecificOutput" in json.dumps(w)]
    out = hook[0]["response"]["response"]
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny" and out["continue"] is False
    assert (q[0]["expires_at"] - q[0]["created_at"]) == pytest.approx(env[0].providers.approval_expiry_minutes * 60)


@pytest.mark.parametrize("approve", [True, False])
def test_resume_applies_exactly_the_decided_action(env, approve):
    data, sink = stream("approval"), []
    tool_input = next(json.loads(x)["request"]["input"]["tool_input"] for x in data.splitlines()
                      if '"hook_callback"' in x)
    key = action_key("PowerShell", tool_input)
    sp = spec_for("approval", data, decisions={key: (approve, "" if approve else "rejected by the user")})
    r = adapter(env, data, sink=sink).run(sp)
    assert env[2].pending() == [] and r.request is None  # no new request for the decided action
    out = [w for w in sink[0].writes if "hookSpecificOutput" in json.dumps(w)][0]["response"]["response"]
    assert out["hookSpecificOutput"]["permissionDecision"] == ("allow" if approve else "deny")
    assert "continue" not in out  # a decided action never stops the run
    other = spec_for("approval", data, decisions={action_key("PowerShell", {"command": "del *"}): (True, "")})
    adapter(env, data).run(other)
    assert len(env[2].pending()) == 1  # an approval covers exactly that action, nothing else


# ---------------- truncation / malformed ----------------

@pytest.mark.parametrize("name", ["reasoning", "execution", "approval", "max_turns"])
def test_truncated_at_every_offset_never_false_completed(env, name):
    env = (env[0], env[1], Store(":memory:"))  # ~40k runs: same store code, no fsync per run
    data = stream(name)
    full = adapter(env, data).run(spec_for(name, data))
    _, end = result_span(data)
    ad = adapter(env, "")
    seen = set()
    for k in range(len(data) + 1):
        ad.transport_factory = lambda **kw: Replay(data[:k], **kw)
        r = ad.run(spec_for(name, data))  # never raises
        seen.add(r.state)
        if k < end:
            assert r.state != RunState.completed, f"false completed at offset {k}"
        else:
            assert r.state == full.state, f"offset {k}: {r.state} != {full.state}"
        if r.state in (RunState.interrupted, RunState.failed):
            assert r.error and r.events[-1].type in (E.interrupted, E.failed)
    assert RunState.interrupted in seen


def test_malformed_json_and_crash_are_interrupted(env):
    data = stream("execution")
    lines = data.splitlines(keepends=True)
    i = next(j for j, x in enumerate(lines) if x.startswith('{"type": "assistant"'))
    cases = {
        "cut line mid-stream": "".join(lines[:i] + [lines[i][:40] + "\n"] + lines[i + 1:]),
        "invalid message": "".join(lines[:i] + ['{"type": "result"}\n'] + lines[i + 1:]),
        "binary junk": "".join(lines[:i] + ['{\x00\x01\xff}\n'] + lines[i + 1:]),
    }
    for what, d in cases.items():
        r = adapter(env, d).run(spec_for("execution", data))
        assert r.state == RunState.interrupted and r.error, what
    cut = data[:result_span(data)[0]]  # the CLI died before its result message
    r = adapter(env, cut, exit_code=1).run(spec_for("execution", data))
    assert r.state == RunState.interrupted and "exit code 1" in r.error
    r = adapter(env, "not json at all\n" + data).run(spec_for("execution", data))  # stray non-JSON is skipped
    assert r.state == RunState.completed


# ---------------- requests: roles, expiry, decline ----------------

def test_only_an_operator_resolves_and_expiry_is_reject(env):
    from humanai.contracts import RequestKind
    s, _, store = env
    now = [1000.0]
    store.clock = lambda: now[0]
    q = store.add_request(RequestKind.approval, "Bash", "Bash: rm -rf x", "run-1", task_id="t1", session_id="s1",
                          key="k", tool_input={"command": "rm -rf x"}, expiry_seconds=900)
    for roles in (["companion"], ["worker"], []):
        with pytest.raises(RequestError) as e:
            store.resolve(str(q.id), True, by="mcp", roles=roles)
        assert e.value.code == "scope_denied"
    assert store.request(str(q.id))["status"] == "pending"
    now[0] += 901
    assert [r["status"] for r in store.expire_due()] == ["expired"]
    with pytest.raises(RequestError, match="already expired"):
        store.resolve(str(q.id), True, by="cli", roles=["operator"])
    d = store.decision("t1")
    assert d["status"] == RequestStatus.expired.value  # expiry is applied like a reject
    q2 = store.add_request(RequestKind.approval, "Bash", "Bash: ls", "run-2", task_id="t2", session_id="s2", key="k2",
                           tool_input={}, expiry_seconds=900)
    assert store.resolve(str(q2.id), False, by="cli", roles=["operator"], reason="no")["status"] == "rejected"
    assert store.contract(store.request(str(q2.id))).status == RequestStatus.rejected


# ---------------- controller: waiting state, wake, decline -> resume ----------------

def test_delegated_step_waits_then_resumes_with_rejection(env, tmp_path):
    s, layout, store = env
    data = stream("approval")
    cwd = recorded_cwd(data)
    s = s.model_copy(update={"tools": s.tools.model_copy(update={"allowed_roots": [cwd]})})
    led = Ledger(tmp_path / "ops.sqlite3")
    sinks: list = []
    ad = ClaudeAdapter(s, layout, store, transport_factory=lambda **kw: sinks.append(Replay(feed[0], **kw)) or sinks[-1])
    feed = [data]
    c = Controller(s, layout, led)
    c.providers = {"claude": ad}
    step = {"act": "execute_authorized_task", "provider": "claude", "prompt": "list the directory", "cwd": cwd,
            "grant": {"roots": [cwd], "tools": ["Read", "Write"]}}
    t, _ = led.submit("ns", "foreground", stimulus(StimulusKind.authorized_task, "ns", Scope.project, "list"),
                      {"steps": [step], "scopes": ["project"]}, idempotent=False)
    assert c.run(led.lease(t["id"], OWNER, 300), OWNER) == TaskState.waiting_for_approval
    t = led.get(t["id"])
    assert t["state"] == "waiting_for_approval" and "humanai approve" in t["summary"]
    [q] = store.pending(t["id"])
    eg = led.egress_log()
    assert eg[0]["purpose"] == "execute:claude" and eg[0]["outcome"] == "sent"  # through the egress door
    assert not led.wake("no-such-task")
    with pytest.raises(RequestError):
        store.resolve(q["id"], True, by="mcp", roles=["companion"])
    store.resolve(q["id"], False, by="cli", roles=["operator"], reason="not now")
    assert led.wake(t["id"]) and led.get(t["id"])["state"] == "queued"
    ex = stream("execution")  # the resumed session continues without the action (same working directory)
    feed[0] = ex.replace(json.dumps(recorded_cwd(ex))[1:-1], json.dumps(cwd)[1:-1])
    assert c.run(led.lease(t["id"], OWNER, 300), OWNER) == TaskState.succeeded
    resumed = sinks[-1]._options
    assert resumed.resume == q["session_id"]
    assert store.decision(t["id"]) is None  # the decision was used once
    acts = [a["result"].status.value for a in led.acts(t["id"])]
    assert acts == ["waiting", "succeeded"]
    runs = store.runs(t["id"])
    assert [r["state"] for r in runs] == ["completed", "waiting_for_approval"]


def test_delegation_refusals_start_nothing(env, tmp_path):
    s, layout, store = env
    ad = adapter(env, stream("reasoning"))
    with pytest.raises(DelegationRefused):
        ad.run(RunSpec(kind="execution", prompt="p", depth=s.providers.max_delegation_depth + 1))
    assert store.runs() == []
    with pytest.raises(GrantDenied):
        grant_tools(s, ["Read", "Bash"])
    led = Ledger(tmp_path / "ops.sqlite3")
    c = Controller(s, layout, led)
    c.providers = {"claude": ad}
    w = str(tmp_path)
    for step, why in (({"provider": "codex"}, "not enabled"),
                      ({"grant": {"roots": [w], "tools": ["Read"]}}, "exceeds the tools policy"),
                      ({"grant": {"roots": [], "tools": ["Bash"]}}, "not grantable")):
        st = {"act": "execute_authorized_task", "provider": "claude", "prompt": "x", "cwd": w, **step}
        t, _ = led.submit("ns", "foreground", stimulus(StimulusKind.authorized_task, "ns", Scope.project, "x"),
                          {"steps": [st], "scopes": ["project"], "depth": 0}, idempotent=False)
        assert c.run(led.lease(t["id"], OWNER, 300), OWNER) == TaskState.failed
        assert why in led.get(t["id"])["summary"]
    assert store.runs() == [] and led.egress_log() == []  # nothing was sent


def test_profiles_reasoning_has_no_tools_execution_has_grant_only(env):
    s, layout, store = env
    from humanai.auth import ProfileStore
    ad = ClaudeAdapter(s, layout, store, profiles=ProfileStore(s, layout), exe="claude")
    o = ad._options(RunSpec(kind="reasoning", prompt="p"), None, None, print)
    assert o.tools == [] and o.mcp_servers == {} and o.setting_sources == [] and not o.allowed_tools and not o.hooks
    assert Path(o.cwd).is_dir() and not any(Path(o.cwd).iterdir())
    sp = RunSpec(kind="execution", prompt="p", cwd="C:/w", roots=("C:/w",), allowed_tools=("Read",), namespace="ns",
                 scopes=("project",), depth=1)
    o = ad._options(sp, None, None, print)
    assert set(o.allowed_tools) == {"Read"} | {f"mcp__humanai__{t}" for t in
                                                ("context_get", "memory_search", "memory_get", "experience_record",
                                                 "memory_correct", "outcome_record", "goal_status")}
    assert "mcp__humanai__cognition_request" in o.disallowed_tools and o.setting_sources == []
    assert o.env["HUMANAI_DELEGATION_DEPTH"] == "1" and o.strict_mcp_config
    [(prof, label)] = [x for x in ProfileStore(s, layout).list() if x[1].startswith("worker:")]
    assert prof.roles == ["worker"] and prof.namespace == "ns" and [x.value for x in prof.allowed_scopes] == ["project"]
    args = o.mcp_servers["humanai"]["args"]
    assert args[-2:] == ["--profile", str(prof.profile_id)] and not any("token" in a.lower() for a in args)


def test_shutdown_cancels_active_runs_as_interrupted(env):
    data = stream("reasoning")

    class Slow(Replay):
        async def _out(self):
            await self._init.wait()
            yield self._init_line
            await anyio.sleep(30)  # a run that is still going when the service stops
            yield self.data

    s, layout, store = env
    ad = ClaudeAdapter(s, layout, store, transport_factory=lambda **kw: Slow(data, **kw))
    import threading
    out = []
    th = threading.Thread(target=lambda: out.append(ad.run(RunSpec(kind="reasoning", prompt="p"))))
    th.start()
    while not ad.active():
        time.sleep(0.01)
    ad.shutdown()
    th.join(10)
    assert out[0].state == RunState.interrupted and "shutdown" in out[0].error
    assert store.run(out[0].run_id)["state"] == "interrupted"
    cancel = threading.Event()
    ad2 = ClaudeAdapter(s, layout, store, transport_factory=lambda **kw: Slow(data, **kw))
    th = threading.Thread(target=lambda: out.append(ad2.run(RunSpec(kind="reasoning", prompt="p"), cancel)))
    th.start()
    while not ad2.active():
        time.sleep(0.01)
    cancel.set()
    th.join(10)
    assert out[1].state == RunState.cancelled and out[1].events[-1].type == E.cancelled


def test_reconcile_marks_orphaned_runs_interrupted(env):
    store = env[2]
    store.start_run(RunSpec(kind="execution", prompt="p", run_id=str(uuid.uuid4())), "claude", None)
    assert len(store.reconcile()) == 1 and store.runs()[0]["state"] == "interrupted"


def test_only_the_egress_door_calls_transmit():
    bad = [f"{f.relative_to(SRC)}:{n.lineno}" for f in SRC.rglob("*.py")
           for n in ast.walk(ast.parse(f.read_text(encoding="utf-8")))
           if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "transmit"
           and f.relative_to(SRC) != Path("cognition") / "egress.py"]
    assert bad == []


def test_timeout_is_interrupted(env):
    s, layout, store = env
    s = s.model_copy(update={"providers": s.providers.model_copy(update={"run_timeout_seconds": 0.5})})
    data = stream("reasoning")

    class Stalls(Replay):
        async def _out(self):
            await self._init.wait()
            yield self._init_line
            await anyio.sleep(30)
            yield self.data

    r = ClaudeAdapter(s, layout, store, transport_factory=lambda **kw: Stalls(data, **kw)).run(
        RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.interrupted and "timeout" in r.error and r.events[-1].type == E.interrupted


def test_question_is_an_input_request_and_the_answer_resumes(env, tmp_path):
    """Derived from the approval recording: the same hook callback, but for Claude Code's AskUserQuestion tool."""
    s, layout, store = env
    q_input = {"questions": [{"question": "Which file should I edit?", "header": "File", "options": [], "multiSelect": False}]}
    lines = []
    for line in stream("approval").splitlines():
        d = json.loads(line)
        if d.get("request", {}).get("subtype") == "hook_callback":
            d["request"]["input"]["tool_name"] = "AskUserQuestion"
            d["request"]["input"]["tool_input"] = q_input
        lines.append(json.dumps(d))
    data = "\n".join(lines) + "\n"
    cwd = recorded_cwd(data)
    s = s.model_copy(update={"tools": s.tools.model_copy(update={"allowed_roots": [cwd]})})
    feed, sinks = [data], []
    ad = ClaudeAdapter(s, layout, store, transport_factory=lambda **kw: sinks.append(Replay(feed[0], **kw)) or sinks[-1])
    led = Ledger(tmp_path / "ops.sqlite3")
    c = Controller(s, layout, led)
    c.providers = {"claude": ad}
    step = {"act": "execute_authorized_task", "provider": "claude", "prompt": "fix it", "cwd": cwd,
            "grant": {"roots": [cwd], "tools": ["Read"]}}
    t, _ = led.submit("ns", "foreground", stimulus(StimulusKind.authorized_task, "ns", Scope.project, "x"),
                      {"steps": [step], "scopes": ["project"]}, idempotent=False)
    assert c.run(led.lease(t["id"], OWNER, 300), OWNER) == TaskState.waiting_for_input
    [q] = store.pending(t["id"])
    assert q["kind"] == "input" and q["target"] == "Which file should I edit?"
    store.resolve(q["id"], True, by="cli", roles=["operator"], reason="src/app.py")
    led.wake(t["id"])
    ex = stream("execution")
    feed[0] = ex.replace(json.dumps(recorded_cwd(ex))[1:-1], json.dumps(cwd)[1:-1])
    c.run(led.lease(t["id"], OWNER, 300), OWNER)
    sent = [w for w in sinks[-1].writes if w.get("type") == "user"]
    assert "The user answered your question: src/app.py" in json.dumps(sent)  # the answer is the resumed prompt
    assert sinks[-1]._options.resume == q["session_id"]
