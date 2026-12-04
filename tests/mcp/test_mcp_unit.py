"""WP-08 unit tests: bridge protocol, state gating, on-demand single flight and bounded wait (daemon and
start mocked), plus real subprocess checks of stdout purity and job-object breakaway detection."""
import io
import json
import subprocess
import sys
import threading
import time

import pytest

from humanai import mcp
from humanai.auth import ProfileStore
from humanai.contracts import MCP_TOOLS, ClientKind, ErrorEnvelope, Scope
from humanai.daemon import client
from humanai.lifecycle import control, procs
from humanai.lifecycle.state import update_state
from humanai.settings import load
from mcp_helpers import ENV, spawn_in_job

pytestmark = pytest.mark.unit


def with_(s, section, **kw):
    return s.model_copy(update={section: getattr(s, section).model_copy(update=kw)})


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated root with a companion profile; daemon `endpoint`/`call` and `control.start` faked."""
    s, layout = load(tmp_path / "root ü")
    layout.ensure()
    store = ProfileStore(s, layout)
    p, _ = store.create(ClientKind.claude_code, "default", list(Scope), ["companion"])
    state = {"up": False, "starts": 0, "start_seconds": 0.3, "calls": []}

    def endpoint(_layout):
        if not state["up"]:
            raise client.DaemonDown("daemon is not running; run `humanai start`")
        return {"host": "127.0.0.1", "port": 1}

    def call(_layout, method, path, body=None, token=None, timeout=30, meta=None):
        state["calls"].append(path)
        return {"ok": True, "path": path}

    def start(_s, _layout, kind, say=print, daemon_too=True, lock_wait=0.0):
        state["starts"] += 1
        time.sleep(state["start_seconds"])
        state["up"] = True
        say("daemon: ready in 0.3s (fake)")
        return control.EXIT_OK

    monkeypatch.setattr(client, "endpoint", endpoint)
    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(control, "start", start)
    monkeypatch.setattr(procs, "breakaway_blocked", lambda: None)
    return s, layout, str(p.profile_id), state, store


def run_bridge(s, layout, profile_id, msgs: list) -> dict:
    """Feed lines to an in-process Bridge; returns responses by id (and the raw output lines)."""
    raw = b"".join((m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n" for m in msgs)
    out = io.BytesIO()
    mcp.Bridge(s, layout, profile_id, io.BytesIO(raw), out).run()
    lines = out.getvalue().decode().splitlines()
    resp = {}
    for ln in lines:
        m = json.loads(ln)
        assert m["jsonrpc"] == "2.0"
        resp[m.get("id")] = m
    return resp


def call_msg(i, name, args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}


def result(r):
    res = r["result"]
    assert json.loads(res["content"][0]["text"]) == res["structuredContent"]
    if res["isError"]:
        ErrorEnvelope.model_validate(res["structuredContent"])  # SPEC 9 envelope, exactly
    return res["isError"], res["structuredContent"]


def test_protocol_initialize_list_ping_and_errors(env):
    s, layout, pid, state, _ = env
    r = run_bridge(s, layout, pid, [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "ping"},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
        b"{not json",
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {}},
        call_msg(7, "no_such_tool", {}),
    ])
    assert r[1]["result"]["protocolVersion"] == "2025-06-18"
    assert r[2]["result"]["protocolVersion"] == s.mcp.protocol_versions[0]
    assert r[1]["result"]["capabilities"] == {"tools": {"listChanged": False}}
    tools = r[3]["result"]["tools"]
    assert [t["name"] for t in tools] == list(MCP_TOOLS) and len(tools) == 11
    assert all(t["inputSchema"]["type"] == "object" and t["description"] for t in tools)
    assert r[4]["result"] == {}
    assert r[5]["error"]["code"] == -32601 and r[None]["error"]["code"] == -32700
    assert r[6]["error"]["code"] == -32602
    err, body = result(r[7])
    assert err and body["error"]["code"] == "invalid_argument"
    assert len(r) == 8  # 9 lines in, the notification got no reply


@pytest.mark.parametrize("mode,command", [("off", "humanai on --start"), ("stopped", "humanai start")])
def test_off_and_stopped_answer_disabled_and_never_start(env, mode, command):
    s, layout, pid, state, _ = env
    update_state(layout, mode=mode)
    r = run_bridge(s, layout, pid, [call_msg(i, n, {"query": "x"}) for i, n in enumerate(MCP_TOOLS)]
                   + [call_msg(99, "context_get", {"query": "x"})])
    for i in list(range(len(MCP_TOOLS))) + [99]:
        err, body = result(r[i])
        assert err and body["error"]["code"] == "disabled" and body["error"]["details"]["command"] == command
    assert state["starts"] == 0 and state["calls"] == []
    # disabled wins over a bad token too: every tool call answers `disabled`
    err, body = result(run_bridge(s, layout, "no-such-profile", [call_msg(1, "memory_get", {"ids": []})])[1])
    assert body["error"]["code"] == "disabled"


def test_on_demand_disabled_names_start_command(env):
    s, layout, pid, state, _ = env
    s = with_(s, "lifecycle", on_demand_start=False)
    err, body = result(run_bridge(s, layout, pid, [call_msg(1, "context_get", {"query": "x"})])[1])
    assert err and body["error"]["code"] == "unavailable" and body["error"]["details"]["command"] == "humanai start"
    assert state["starts"] == 0


def test_missing_or_revoked_token_is_unauthenticated_without_start(env):
    s, layout, pid, state, store = env
    err, body = result(run_bridge(s, layout, "0b5e0000-0000-0000-0000-000000000000",
                                  [call_msg(1, "context_get", {"query": "x"})])[1])
    assert body["error"]["code"] == "unauthenticated"
    store.revoke(pid)
    err, body = result(run_bridge(s, layout, pid, [call_msg(1, "context_get", {"query": "x"})])[1])
    assert body["error"]["code"] == "unauthenticated"
    assert state["starts"] == 0 and state["calls"] == []


def test_ten_concurrent_calls_one_start(env):
    s, layout, pid, state, _ = env
    r = run_bridge(s, layout, pid, [call_msg(i, "context_get", {"query": f"q{i}"}) for i in range(10)])
    assert state["starts"] == 1
    assert all(result(r[i]) == (False, {"ok": True, "path": "/v1/tools/context_get"}) for i in range(10))


def test_slow_start_returns_starting_then_succeeds(env):
    s, layout, pid, state, _ = env
    s = with_(s, "lifecycle", on_demand_wait_seconds=0.2)
    state["start_seconds"] = 1.5
    err, body = result(run_bridge(s, layout, pid, [call_msg(1, "memory_search", {"query": "x"})])[1])
    assert err and body["error"]["code"] == "unavailable" and body["error"]["retryable"]
    assert body["error"]["details"]["starting"] is True
    client._starter.join()  # the start kept going after the caller's bounded wait
    err, body = result(run_bridge(s, layout, pid, [call_msg(2, "memory_search", {"query": "x"})])[2])
    assert not err and state["starts"] == 1


def test_breakaway_forbidden_reports_start_command(env, monkeypatch):
    s, layout, pid, state, _ = env
    monkeypatch.setattr(procs, "breakaway_blocked", lambda: "job forbids breakaway")
    err, body = result(run_bridge(s, layout, pid, [call_msg(1, "context_get", {"query": "x"})])[1])
    assert body["error"]["code"] == "unavailable" and "job forbids breakaway" in body["error"]["message"]
    assert body["error"]["details"]["command"] == "humanai start" and state["starts"] == 0


def test_cli_command_starts_on_demand_once(env, capsys):
    from humanai.cli import _client
    s, layout, _pid, state, _ = env
    assert _client(s, layout, "POST", "/v1/tools/memory_search", {"query": "x"}) == 0
    assert _client(s, layout, "POST", "/v1/tools/memory_search", {"query": "y"}) == 0
    assert state["starts"] == 1 and "daemon: ready" in capsys.readouterr().err
    update_state(layout, mode="stopped")
    assert _client(s, layout, "POST", "/v1/pause") == 3 and "disabled" in capsys.readouterr().err


NOISY = r"""
import os, subprocess, sys
from humanai import mcp
from humanai.settings import load
s, layout = load(sys.argv[1])
def noisy(self, name, args):
    print("stray print to stdout")
    os.write(1, b"raw write to fd 1\n")
    subprocess.run([sys.executable, "-c", "print('child inheriting stdout')"])
    return {"ok": True}
mcp.Bridge.call_tool = noisy
sys.exit(mcp.main(s, layout, "p"))
"""


def test_stdout_is_protocol_only_even_when_code_prints(tmp_path):
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, call_msg(2, "context_get", {})]
    r = subprocess.run([sys.executable, "-c", NOISY, str(tmp_path)], capture_output=True, env=ENV,
                       input="".join(json.dumps(m) + "\n" for m in msgs).encode(), timeout=60)
    out = r.stdout.decode().splitlines()
    assert r.returncode == 0 and len(out) == 2, (out, r.stderr)
    assert all(json.loads(ln)["jsonrpc"] == "2.0" for ln in out)
    err = r.stderr.decode()
    for noise in ("stray print to stdout", "raw write to fd 1", "child inheriting stdout"):
        assert noise in err  # diverted to stderr, not lost


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
@pytest.mark.parametrize("breakaway", [True, False])
def test_breakaway_detection_inside_a_real_job(breakaway, tmp_path):
    out = tmp_path / "out.txt"
    code = ("import sys; from pathlib import Path; from humanai.lifecycle.procs import breakaway_blocked; "
            "Path(sys.argv[1]).write_text(repr(breakaway_blocked()))")
    job, proc = spawn_in_job([sys.executable, "-c", code, str(out)], breakaway)
    proc.wait(60)
    job.Close()
    assert (out.read_text() == "None") is breakaway, out.read_text()


SPAWNING = r"""
import subprocess, sys
from humanai import mcp
from humanai.settings import load
s, layout = load(sys.argv[1])
def spawn(self, name, args):  # a child inheriting the standard handles, as during an on-demand start
    subprocess.run([sys.executable, "-c", "pass"], timeout=60)
    return {"ok": True}
mcp.Bridge.call_tool = spawn
sys.exit(mcp.main(s, layout, "p"))
"""


def test_child_process_while_client_keeps_stdin_open(tmp_path):
    """Regression (incident 2026-11-30): with the bridge blocked reading an open stdin pipe, a child that
    inherited stdin hung until the client wrote again; real clients keep stdin open between calls."""
    p = subprocess.Popen([sys.executable, "-c", SPAWNING, str(tmp_path)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ENV)
    got: list[bytes] = []
    reader = threading.Thread(target=lambda: got.extend([p.stdout.readline(), p.stdout.readline()]), daemon=True)
    reader.start()
    for m in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, call_msg(2, "context_get", {})):
        p.stdin.write((json.dumps(m) + "\n").encode())
    p.stdin.flush()
    reader.join(30)  # stdin stays open meanwhile
    try:
        assert len(got) == 2 and json.loads(got[1])["result"]["structuredContent"] == {"ok": True}, got
    finally:
        p.stdin.close()
        p.wait(30)
