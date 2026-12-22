"""WP-14 unit (labeled): normalization, truncation/malformed streams, approval/input/expiry/decline, profiles, depth.

Recorded real App Server streams (`streams/*.jsonl`, made by `record.py`) are replayed through the SDK's OWN
`CodexClient`: its reader thread, JSON-RPC framing and parsing, message router, typed models and server-request
answering. Only the OS process is replaced: each client request releases the recorded lines up to its recorded
answer (the id rewritten to the client's), and a cut stream ends with EOF, as a dead process would.
Real SQLite stores, real controller, real egress door.
"""
import ast
import json
import queue
import threading
import time
from pathlib import Path

import pytest
from openai_codex.client import CodexClient

from humanai.auth import ProfileStore
from humanai.cognition import Controller, stimulus
from humanai.contracts import ProviderEventType as E
from humanai.contracts import RunState, Scope, StimulusKind, TaskState
from humanai.ledger import Ledger
from humanai.providers.base import DelegationRefused, RequestError, RunSpec, Store
from humanai.providers.claude import MEMORY_TOOLS, GrantDenied
from humanai.providers.codex import CodexAdapter, diagnose, grant_tools, granted
from humanai.settings import load

pytestmark = pytest.mark.unit
STREAMS = Path(__file__).with_name("streams")
SRC = Path(__file__).resolve().parents[3] / "src" / "humanai"
OWNER = "test-owner"


def stream(name: str) -> str:
    return (STREAMS / f"{name}.jsonl").read_text(encoding="utf-8")


def lines(data: str) -> list[dict]:
    return [json.loads(x) for x in data.splitlines()]


def dump(ds: list[dict]) -> str:
    return "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in ds)


def recorded_cwd(data: str) -> str:
    return next(d["result"]["cwd"] for d in lines(data) if isinstance(d.get("result"), dict) and "thread" in d["result"])


def _response(line: str) -> dict | None:
    try:
        d = json.loads(line)
    except ValueError:
        return None
    return d if isinstance(d, dict) and "id" in d and "method" not in d and ("result" in d or "error" in d) else None


class _Out:
    def __init__(self, proc):
        self.proc = proc

    def readline(self) -> str:
        line = self.proc.q.get()
        if line == "":
            self.proc.dead = True  # the reader saw EOF: the process is gone, writes fail from now on
        return line


class FakeProc:
    """The recorded runtime: answers each client request with the next recorded answer, then streams the recorded
    notifications/server requests that followed it. Past the end (or the cut) it is a dead process: EOF on stdout,
    BrokenPipe on stdin. `stall` keeps it alive without output instead (a run that is still going)."""

    def __init__(self, data: str, stall: bool = False):
        self.lines, self.i, self.stall = data.splitlines(keepends=True), 0, stall
        self.q: queue.Queue[str] = queue.Queue()
        self.stdin, self.stdout, self.stderr, self.pid, self.returncode = self, _Out(self), None, 0, None
        self.writes: list[dict] = []
        self.dead = self.ended = False

    def write(self, s: str) -> None:
        if self.dead:
            raise BrokenPipeError("the runtime exited")
        for part in s.splitlines():
            m = json.loads(part)
            self.writes.append(m)
            if "method" in m and "id" in m:
                self._release(m["id"])

    def _release(self, rid) -> None:
        while self.i < len(self.lines):
            line = self.lines[self.i]
            self.i += 1
            d = _response(line)
            if d is not None:
                d["id"] = rid
                self.q.put(json.dumps(d, ensure_ascii=False) + ("\n" if line.endswith("\n") else ""))
                break
            self.q.put(line)
        while self.i < len(self.lines) and _response(self.lines[self.i]) is None:
            self.q.put(self.lines[self.i])
            self.i += 1
        if self.i >= len(self.lines) and not self.stall:
            self.terminate()

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def terminate(self) -> None:
        if not self.ended:
            self.ended = True
            self.q.put("")

    kill = terminate

    def wait(self, timeout=None) -> int:
        return 0

    def requests(self, method: str) -> list[dict]:
        return [w for w in self.writes if w.get("method") == method]

    def answers(self) -> list[dict]:
        return [w["result"] for w in self.writes if "result" in w]


class Replay(CodexClient):
    def __init__(self, cfg, handler, data: str, stall: bool = False):
        super().__init__(cfg, approval_handler=handler)
        self.fake, self.cfg = FakeProc(data, stall), cfg

    def start(self) -> None:
        self._proc = self.fake
        self._start_reader_thread()


@pytest.fixture
def env(tmp_path):
    s, layout = load(tmp_path)
    return s, layout, Store(tmp_path / "ops.sqlite3")


def adapter(s, layout, store, data, stall: bool = False, sinks: list | None = None, **kw) -> CodexAdapter:
    feed = data if isinstance(data, list) else [data]

    def make(cfg, handler):
        c = Replay(cfg, handler, feed[0], stall)
        if sinks is not None:
            sinks.append(c)
        return c
    return CodexAdapter(s, layout, store, client_factory=make, **kw)


def exec_spec(data: str, tools=("read", "edit"), **kw) -> RunSpec:
    cwd = recorded_cwd(data)
    return RunSpec(kind="execution", prompt="p", cwd=cwd, roots=(cwd,), allowed_tools=tools,
                   task_id=kw.pop("task_id", "t"), **kw)


def server_requests(data: str) -> list[dict]:
    return [d for d in lines(data) if "method" in d and "id" in d]


def turn_completed_end(data: str) -> int:
    """Offset just past the turn/completed JSON (a complete final line parses without its newline)."""
    i = 0
    for line in data.splitlines(keepends=True):
        if json.loads(line).get("method") == "turn/completed":
            return i + len(line.rstrip("\n"))
        i += len(line)
    raise AssertionError("no turn/completed")


# ---------------- normalization ----------------

def test_reasoning_stream_normalizes(env):
    s, layout, store = env
    data, sinks = stream("reasoning"), []
    r = adapter(s, layout, store, data, sinks=sinks).run(RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.completed and r.text.strip() == "OK" and r.error is None
    thread = next(d["result"]["thread"]["id"] for d in lines(data) if "thread" in (d.get("result") or {}))
    assert r.session_id == thread and store.run(r.run_id)["session_id"] == thread
    types = [e.type for e in r.events]
    assert types[0] == E.run_started and E.text_delta in types and types[-2:] == [E.usage, E.completed]
    assert r.usage.input_tokens > 0 and r.usage.output_tokens > 0 and r.usage.usd is None
    assert r.meta["turn_status"] == "completed" and r.meta["turn_id"] and r.meta["sandbox"] == "readOnly"
    assert [e.seq for e in r.events] == list(range(len(r.events)))
    assert store.run(r.run_id)["state"] == "completed"


def test_execution_grant_accepts_edits_inside_the_roots(env):
    s, layout, store = env
    data, sinks = stream("execution"), []
    r = adapter(s, layout, store, data, sinks=sinks).run(exec_spec(data))
    assert r.state == RunState.completed and "hello.txt" in r.text and store.pending() == []
    assert {"decision": "accept"} in sinks[0].fake.answers()  # the file change inside the granted root
    assert ("fileChange" in [e.tool_name for e in r.events if e.type == E.tool_started])
    done = [e for e in r.events if e.type == E.tool_result]
    assert done and any(e.provider_meta.get("paths") for e in done)


@pytest.mark.parametrize("tools,roots", [(("read",), None), (("read", "edit"), "elsewhere")])
def test_edit_without_grant_or_outside_roots_waits(env, tmp_path, tools, roots):
    s, layout, store = env
    data, sinks = stream("execution"), []
    sp = exec_spec(data, tools=tools)
    if roots:
        sp.roots = (str(tmp_path / roots),)
    r = adapter(s, layout, store, data, sinks=sinks).run(sp)
    assert r.state == RunState.waiting_for_approval and r.request.action == "file_change"
    assert "hello.txt" in r.request.target
    assert sinks[0].fake.answers()[0] == {"decision": "cancel"}  # stops the turn: nothing is written


def test_approval_request_persisted_and_run_stops(env):
    s, layout, store = env
    data, sinks = stream("approval"), []
    r = adapter(s, layout, store, data, sinks=sinks).run(exec_spec(data))
    assert r.state == RunState.waiting_for_approval and r.request is not None
    [q] = store.pending("t")
    assert q["kind"] == "approval" and q["action"] == "command" and "print(12345)" in q["target"]
    assert q["session_id"] == r.session_id and q["run_id"] == r.run_id
    assert E.approval_required in [e.type for e in r.events]
    assert sinks[0].fake.answers() == [{"decision": "cancel"}]  # every server request stopped, nothing accepted
    assert store.run(r.run_id)["state"] == "waiting_for_approval"


@pytest.mark.parametrize("approve", [True, False])
def test_resume_applies_exactly_the_decided_action(env, approve):
    s, layout, store = env
    data = stream("approval")
    adapter(s, layout, store, data).run(exec_spec(data))
    [q] = store.pending("t")
    sinks = []
    sp = exec_spec(data, resume=q["session_id"], decisions={q["action_key"]: (approve, "" if approve else "no")})
    r = adapter(s, layout, store, data, sinks=sinks).run(sp)
    f = sinks[0].fake
    assert f.requests("thread/resume")[0]["params"]["threadId"] == q["session_id"] and not f.requests("thread/start")
    assert f.answers()[0] == ({"decision": "accept"} if approve else {"decision": "decline"})
    assert r.request is None and len(store.pending("t")) == 1  # no new request: the decision covered it


@pytest.mark.parametrize("name", ["reasoning", "execution", "approval"])
def test_truncated_at_every_offset_never_false_completed(tmp_path, name):
    """Every cut of the recorded stream, from 0 to its full length, through the whole adapter. Each run waits on
    thread handoffs (~10 ms), so the offsets are split over worker threads, each with its own install and store."""
    data = stream(name)
    end = turn_completed_end(data) if name != "approval" else len(data) + 1  # the approval turn never completes
    problems, seen, workers = [], set(), 8

    def sweep(w: int) -> None:
        s, layout = load(tmp_path / f"w{w}")  # a dead reader is noticed on the watcher's poll: poll fast here
        s = s.model_copy(update={"providers": s.providers.model_copy(update={"cancel_poll_seconds": 0.002})})
        store = Store(":memory:")
        for k in range(w, len(data) + 1, workers):
            sp = RunSpec(kind="reasoning", prompt="p") if name == "reasoning" else exec_spec(data, task_id=f"t{k}")
            try:
                r = adapter(s, layout, store, data[:k]).run(sp)
            except Exception as e:  # never an exception out of a run
                problems.append((k, repr(e)))
                continue
            seen.add(r.state)
            if r.state == RunState.completed and k < end:
                problems.append((k, "false completed"))
            elif r.state not in (RunState.completed, RunState.interrupted, RunState.failed,
                                 RunState.waiting_for_approval):
                problems.append((k, r.state))
            elif r.state in (RunState.interrupted, RunState.failed) and r.events[-1].type not in (E.interrupted,
                                                                                                   E.failed):
                problems.append((k, "no terminal event"))
        store.close()

    threads = [threading.Thread(target=sweep, args=(w,)) for w in range(workers)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert problems == []
    assert RunState.interrupted in seen and (RunState.completed in seen or name == "approval")


def test_malformed_json_and_dead_runtime_are_interrupted(env):
    s, layout, store = env
    ds = stream("reasoning").splitlines(keepends=True)
    bad = "".join(ds[:-3]) + '{"method": "item/agentMessage/delta", "params": {"delta": "O\n' + "".join(ds[-2:])
    r = adapter(s, layout, store, bad).run(RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.interrupted and "Invalid JSON-RPC line" in r.error
    r = adapter(s, layout, store, "".join(ds[:-1])).run(RunSpec(kind="reasoning", prompt="p"))  # exits before end
    assert r.state == RunState.interrupted and r.events[-1].type == E.interrupted


def test_failed_turn_is_failed_not_completed(env):
    s, layout, store = env
    ds = lines(stream("reasoning"))
    for d in ds:
        if d.get("method") == "turn/completed":
            d["params"]["turn"].update(status="failed", error={"message": "usage limit reached"})
    r = adapter(s, layout, store, dump(ds)).run(RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.failed and "usage limit reached" in r.error


# ---------------- requests of other kinds ----------------

def _variant(method: str, params: dict) -> str:
    ds = lines(stream("approval"))
    for d in ds:
        if d.get("method") == "item/commandExecution/requestApproval":
            d["method"] = method
            d["params"] = {**{k: d["params"][k] for k in ("threadId", "turnId", "itemId")}, **params}
    return dump(ds)


def test_input_request_waits_and_closes_the_run(env):
    s, layout, store = env
    data, sinks = _variant("item/tool/requestUserInput", {"isBlocking": True, "questions": [
        {"id": "q1", "header": "File", "question": "Which file should I edit?", "options": None}]}), []
    r = adapter(s, layout, store, data, sinks=sinks).run(exec_spec(data))
    assert r.state == RunState.waiting_for_input and r.request.kind.value == "input"
    assert "Which file should I edit?" in r.request.target
    assert sinks[0].fake.answers()[0] == {"answers": {}}
    assert E.input_required in [e.type for e in r.events]


@pytest.mark.parametrize("method,params,answer", [
    ("item/permissions/requestApproval", {"cwd": "C:/w", "startedAtMs": 1, "permissions": {"network": {"enabled": True}}},
     {"permissions": {}}),
    ("execCommandApproval", {"command": ["curl", "x"], "cwd": "C:/w", "callId": "c", "conversationId": "x"},
     {"decision": "abort"}),
    ("mcpServer/elicitation/request", {"serverName": "s", "message": "token?"}, {"action": "cancel"}),
])
def test_every_request_kind_is_refused_and_persisted(env, method, params, answer):
    s, layout, store = env
    data, sinks = _variant(method, params), []
    r = adapter(s, layout, store, data, sinks=sinks).run(exec_spec(data))
    assert r.state in (RunState.waiting_for_approval, RunState.waiting_for_input) and r.request is not None
    assert sinks[0].fake.answers()[0] == answer


def test_unknown_server_request_gets_no_grant(env):
    s, layout, store = env
    data, sinks = _variant("item/tool/call", {"tool": "x", "arguments": {}}), []
    r = adapter(s, layout, store, data, sinks=sinks).run(exec_spec(data))
    assert sinks[0].fake.answers()[0] == {} and store.pending() == [] and r.request is None


def test_reasoning_refuses_every_request_and_fails_on_tool_use(env):
    s, layout, store = env
    data, sinks = stream("approval"), []
    r = adapter(s, layout, store, data, sinks=sinks).run(RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.failed and "reasoning run used or requested tools" in r.error
    assert sinks[0].fake.answers() == [{"decision": "cancel"}] and store.pending() == []


def test_operator_mcp_server_still_active_fails_closed(env):
    s, layout, store = env
    ds = lines(stream("reasoning"))
    for d in ds:
        if isinstance(d.get("result"), dict) and "data" in d["result"]:
            assert [x["name"] for x in d["result"]["data"]] == ["operator_server"]  # recorded: disabled
            d["result"]["data"][0]["runtimeStatus"] = "connected"
    sinks = []
    r = adapter(s, layout, store, dump(ds), sinks=sinks).run(RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.failed and "operator_server" in r.error
    assert sinks[0].fake.requests("turn/start") == []  # nothing was sent to the model


# ---------------- profiles, grants, guards ----------------

def test_profiles_reasoning_has_no_tools_execution_has_grant_only(env):
    s, layout, store = env
    sinks = []
    data = stream("reasoning")
    adapter(s, layout, store, data, sinks=sinks).run(RunSpec(kind="reasoning", prompt="p"))
    p = sinks[0].fake.requests("thread/start")[0]["params"]
    assert p["sandbox"] == "read-only" and p["approvalPolicy"] == "untrusted" and p["baseInstructions"]
    feats = p["config"]["features"]
    assert all(feats[f] is False for f in ("shell_tool", "unified_exec", "apps", "plugins", "multi_agent"))
    assert p["config"]["mcp_servers"] == {"operator_server": {"command": "disabled", "enabled": False}}
    assert p["config"]["web_search"] == "disabled" and p["serviceName"] == "humanai"
    assert Path(p["cwd"]).is_dir() and not any(Path(p["cwd"]).iterdir())
    assert sinks[0].fake.requests("turn/start")[0]["params"]["effort"] == "low"
    ex, sinks = stream("execution"), []
    ps = ProfileStore(s, layout)
    sp = exec_spec(ex, tools=("read",), namespace="ns", scopes=("project",), depth=1)
    sp.roots = (sp.cwd, "C:/other root")
    adapter(s, layout, store, ex, sinks=sinks, profiles=ps).run(sp)
    p = sinks[0].fake.requests("thread/start")[0]["params"]
    assert p["sandbox"] == "read-only" and p["cwd"] == sp.cwd  # no `edit` grant: no writes at all
    assert p["config"]["sandbox_workspace_write"]["writable_roots"] == ["C:/other root"]
    assert "shell_tool" not in p["config"]["features"] and p["config"]["features"]["apps"] is False
    mem = p["config"]["mcp_servers"]["humanai"]
    assert mem["enabled_tools"] == list(MEMORY_TOOLS) and "cognition_request" not in mem["enabled_tools"]
    [(prof, _)] = [x for x in ps.list() if x[1].startswith("worker:")]
    assert prof.roles == ["worker"] and mem["args"][-2:] == ["--profile", str(prof.profile_id)]
    assert not any("token" in a.lower() for a in mem["args"])
    assert sinks[0].cfg.env["HUMANAI_DELEGATION_DEPTH"] == "1"


def test_grant_rules(tmp_path):
    s, _ = load(tmp_path)
    assert grant_tools(s, ["read", "edit"]) == ("read", "edit")
    with pytest.raises(GrantDenied):
        grant_tools(s, ["shell"])
    w, w2, secret = (str(tmp_path / n) for n in ("w", "w2", "secret"))  # absolute on every platform
    sp = RunSpec(kind="execution", prompt="p", cwd=w, roots=(w,), allowed_tools=("read",))
    rd = {"cwd": w, "commandActions": [{"type": "read", "path": f"{w}/a.txt", "command": "cat a.txt"}]}
    assert granted("command", rd, {}, sp)
    assert not granted("command", {**rd, "commandActions": rd["commandActions"] + [{"type": "unknown",
                                                                                     "command": "rm x"}]}, {}, sp)
    assert not granted("command", {"cwd": w, "commandActions": [{"type": "read", "path": secret}]}, {}, sp)
    assert not granted("command", {"cwd": w, "commandActions": []}, {}, sp)
    items = {"i": {"changes": [{"path": f"{w}/x.py"}]}}
    assert not granted("file_change", {"itemId": "i"}, items, sp)  # no `edit` grant
    sp.allowed_tools = ("edit",)
    assert granted("file_change", {"itemId": "i"}, items, sp)
    assert not granted("file_change", {"itemId": "i", "grantRoot": str(tmp_path)}, items, sp)  # asks to widen the sandbox
    assert not granted("file_change", {"itemId": "i"}, {"i": {"changes": [{"path": f"{w2}/x"}]}}, sp)


def test_depth_and_missing_binary(env, tmp_path):
    s, layout, store = env
    with pytest.raises(DelegationRefused):
        adapter(s, layout, store, "").run(RunSpec(kind="execution", prompt="p", depth=2))
    assert store.runs() == []
    s2 = s.model_copy(update={"providers": s.providers.model_copy(update={"codex_exe": str(tmp_path / "no.exe")})})
    dg = diagnose(s2)
    assert not dg.available and "missing binary" in dg.detail and "codex_exe" in dg.action
    r = CodexAdapter(s2, layout, store).run(RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.failed and "missing binary" in r.error


def test_only_the_egress_door_calls_transmit():
    bad = [f"{f.relative_to(SRC)}:{n.lineno}" for f in SRC.rglob("*.py")
           for n in ast.walk(ast.parse(f.read_text(encoding="utf-8")))
           if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "transmit"
           and f.relative_to(SRC) != Path("cognition") / "egress.py"]
    assert bad == []


# ---------------- cancellation, shutdown, timeout, budget ----------------

def _stalled() -> str:
    return "".join(x for x in stream("reasoning").splitlines(keepends=True) if '"turn/completed"' not in x)


def _background(ad, sp, cancel=None):
    out = []
    th = threading.Thread(target=lambda: out.append(ad.run(sp, cancel)))
    th.start()
    deadline = time.time() + 10
    while not ad.active() and time.time() < deadline:
        time.sleep(0.01)
    return th, out


def test_cancel_and_shutdown_and_timeout_and_budget(env):
    s, layout, store = env
    cancel = threading.Event()
    th, out = _background(adapter(s, layout, store, _stalled(), stall=True), RunSpec(kind="reasoning", prompt="p"),
                          cancel)
    time.sleep(0.2)
    cancel.set()
    th.join(10)
    assert out[0].state == RunState.cancelled and out[0].events[-1].type == E.cancelled
    ad = adapter(s, layout, store, _stalled(), stall=True)
    th, out = _background(ad, RunSpec(kind="reasoning", prompt="p"))
    ad.shutdown()
    th.join(10)
    assert out[0].state == RunState.interrupted and "shutdown" in out[0].error
    assert store.run(out[0].run_id)["state"] == "interrupted"
    s2 = s.model_copy(update={"providers": s.providers.model_copy(update={"run_timeout_seconds": 0.5})})
    r = adapter(s2, layout, store, _stalled(), stall=True).run(RunSpec(kind="reasoning", prompt="p"))
    assert r.state == RunState.interrupted and "timeout" in r.error
    r = adapter(s, layout, store, _stalled(), stall=True).run(RunSpec(kind="reasoning", prompt="p", token_cap=10))
    assert r.state == RunState.failed and "budget exceeded" in r.error


# ---------------- controller: waiting state, operator decision / expiry -> resume ----------------

@pytest.mark.parametrize("decision", ["approve", "reject", "expire"])
def test_delegated_step_waits_then_resumes_with_the_decision(env, tmp_path, decision):
    s, layout, store = env
    data = stream("approval")
    cwd = recorded_cwd(data)
    s = s.model_copy(update={"tools": s.tools.model_copy(update={"allowed_roots": [cwd]})})
    led = Ledger(tmp_path / "ops.sqlite3")
    now = [time.time()]
    store.clock = lambda: now[0]
    feed, sinks = [data], []
    ad = adapter(s, layout, store, feed, sinks=sinks)
    c = Controller(s, layout, led)
    c.providers = {"codex": ad}
    step = {"act": "execute_authorized_task", "provider": "codex", "prompt": "print a number", "cwd": cwd,
            "grant": {"roots": [cwd], "tools": ["read", "edit"]}}
    t, _ = led.submit("ns", "foreground", stimulus(StimulusKind.authorized_task, "ns", Scope.project, "x"),
                      {"steps": [step], "scopes": ["project"]}, idempotent=False)
    assert c.run(led.lease(t["id"], OWNER, 300), OWNER) == TaskState.waiting_for_approval
    assert "humanai approve" in led.get(t["id"])["summary"]
    [q] = store.pending(t["id"])
    assert led.egress_log()[0]["purpose"] == "execute:codex"  # through the egress door
    with pytest.raises(RequestError):
        store.resolve(q["id"], True, by="mcp", roles=["companion"])
    if decision == "expire":
        now[0] += s.providers.approval_expiry_minutes * 60 + 1
        assert [r["status"] for r in store.expire_due()] == ["expired"]
    else:
        store.resolve(q["id"], decision == "approve", by="cli", roles=["operator"], reason="r")
    assert led.wake(t["id"])
    ds = lines(data)  # the resumed thread asks again for the same command, then finishes its turn
    for d in ds:
        if d.get("method") == "turn/completed":
            d["params"]["turn"]["status"] = "completed"
    feed[0] = dump(ds)
    assert c.run(led.lease(t["id"], OWNER, 300), OWNER) == TaskState.succeeded
    f = sinks[-1].fake
    assert f.requests("thread/resume")[0]["params"]["threadId"] == q["session_id"]
    assert f.answers()[0] == ({"decision": "accept"} if decision == "approve" else {"decision": "decline"})
    prompt = f.requests("turn/start")[0]["params"]["input"]
    assert ("approved" if decision == "approve" else "rejected") in json.dumps(prompt)
    assert store.decision(t["id"]) is None and store.pending(t["id"]) == []
    assert [a["result"].status.value for a in led.acts(t["id"])] == ["waiting", "succeeded"]
    led.close()
