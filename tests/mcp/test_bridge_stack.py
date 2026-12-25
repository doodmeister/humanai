"""WP-08 integration: real bridge processes against a real daemon on an isolated native install (root with a
space, `ü`, `漢`; real Neo4j + MiniLM + LanceDB). Tests run in file order and share one install.
Run from PowerShell (the graceful Neo4j stop needs a console; see AGENTS.md)."""
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import psutil
import pytest

from humanai.contracts import ErrorEnvelope
from humanai.lifecycle import registry
from humanai.lifecycle.state import read_state
from humanai.settings import load
from mcp_helpers import McpClient, cli, make_root, spawn_in_job, wait_until, write_settings

pytestmark = pytest.mark.integration
IDLE = "[daemon]\ntick_seconds = 1\n[lifecycle]\nidle_shutdown_minutes = 0.1\n"  # 6 s idle window
NO_IDLE = "[daemon]\ntick_seconds = 1\n"
CLIENT = r"""
import json, subprocess, sys, time
from pathlib import Path
root, profile, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
b = subprocess.Popen([sys.executable, "-m", "humanai", "--root", root, "mcp", "--profile", profile],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
for m in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
          {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
           "params": {"name": "memory_search", "arguments": {"query": "Orion build server"}}}):
    b.stdin.write((json.dumps(m) + "\n").encode()); b.stdin.flush()
lines = [b.stdout.readline().decode(), b.stdout.readline().decode()]
out.write_text(json.dumps({"bridge_pid": b.pid, "lines": lines}), encoding="utf-8")
time.sleep(3600)  # a live client: killed only when its job is closed
"""


def err(body: dict) -> str:
    ErrorEnvelope.model_validate(body)  # every tool error is exactly the SPEC 9 envelope
    return body["error"]["code"]


def profile(root, kind: str) -> str:
    rc, out = cli(root, "profile", "create", "--kind", kind, "--roles", "companion", "--label", f"test-{kind}")
    assert rc == 0, out
    return json.loads(out)["profile_id"]


def daemons(layout) -> list[int]:
    return [e.pid for e in registry.alive(layout, "daemon") if e.role == "daemon"]


def idle_stopped(layout) -> bool:
    return not registry.alive(layout) and read_state(layout).get("last_shutdown_reason") == "idle"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    base = tmp_path_factory.getbasetemp()
    root = make_root(base, "mcp root ü 漢")
    cwd1, cwd2 = base / "client one", base / "client two ü 漢"
    cwd1.mkdir()
    cwd2.mkdir()
    rc, out = cli(root, "install", timeout=900)
    assert rc == 0, out
    try:
        yield {"root": root, "layout": load(root)[1], "cwd1": cwd1, "cwd2": cwd2,
               "a": profile(root, "claude_code"), "b": profile(root, "codex"), "base": base}
    finally:
        rc, out = cli(root, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out


def test_m2_two_clients_one_daemon_end_to_end(env):
    root, layout = env["root"], env["layout"]
    rc, out = cli(root, "start")
    assert rc == 0 and "daemon: ready" in out, out
    a = McpClient(root, env["a"], cwd=env["cwd1"])
    b = McpClient(root, env["b"], cwd=env["cwd2"])  # space + non-ASCII working directory
    try:
        assert a.initialize()["serverInfo"]["name"] == "humanai" and b.initialize()
        e, rec = a.tool("experience_record", {"event": {"content": "the build server for Orion is called Kestrel",
                                                        "occurred_at": "2026-11-30T09:00:00Z", "source_actor": "user"},
                                              "idempotency_key": "m2-orion"})
        assert not e and rec["indexing_status"] == "indexed", rec
        mid = rec["memory_ids"][0]
        e, pkt = b.tool("context_get", {"query": "what is Orion's build server called?"})
        assert not e and mid in [i["memory_id"] for i in pkt["items"]] and pkt["evidence_ids"], pkt
        e, hits = b.tool("memory_search", {"query": "Kestrel"})
        assert not e and mid in [h["record"]["id"] for h in hits["hits"]], hits
        e, fixed = b.tool("memory_correct", {"memory_id": mid, "correction": "the build server for Orion is called "
                                             "Merlin", "expected_version": 1})
        assert not e and fixed["supersedes"] == mid, fixed
        e, stale = a.tool("memory_correct", {"memory_id": mid, "correction": "Orion's build server is Osprey",
                                             "expected_version": 1})
        assert e and err(stale) == "version_conflict" and stale["error"]["details"]["current_version"] >= 2, stale
        e, pkt = a.tool("context_get", {"query": "what is Orion's build server called?"})
        top = [i for i in pkt["items"] if "Orion" in i["content"]]
        assert top and "Merlin" in top[0]["content"], pkt  # the correction is what client A now recalls
        assert top[0]["source"] == "relayed by Codex", pkt  # WP-30: and it can see which client made it
        e, own = a.tool("memory_get", {"ids": [mid, fixed["memory_id"]]})
        made = {r["id"]: (r["provenance"]["source_type"], r["epistemic_status"]) for r in own["records"]}
        assert not e and made == {mid: ("mcp:claude_code", "user_asserted"),
                                  fixed["memory_id"]: ("correction:codex", "user_asserted")}, made
        e, got = a.tool("memory_get", {"ids": [fixed["memory_id"], "00000000-0000-0000-0000-000000000001"]})
        assert not e and len(got["records"]) == 1 and len(got["not_found"]) == 1, got
        e, body = a.tool("goal_status", {"goal_id": "00000000-0000-0000-0000-000000000002"})
        assert e and err(body) == "not_found", body  # built by WP-11: an unknown goal is not found
        e, body = a.tool("context_get", {"query": "x", "scope": "nonsense"})
        assert e and err(body) == "invalid_argument", body
        assert daemons(layout) == [json.loads([x for x in cli(root, "status")[1].splitlines()
                                               if "status_json" in x][0])["status_json"]["pid"]]
        rc, out = cli(root, "profile", "revoke", env["b"])
        assert rc == 0, out
        e, body = b.tool("context_get", {"query": "Orion"})
        assert e and err(body) == "unauthenticated", body
        e, _ = a.tool("context_get", {"query": "Orion"})  # the other client keeps working
        assert not e
    finally:
        for c in (a, b):
            assert c.close() == 0
            c.assert_pure()
    assert len(daemons(layout)) == 1, "disconnecting clients must not stop the shared daemon"


def test_stopped_and_off_answer_disabled_and_start_nothing(env):
    root, layout = env["root"], env["layout"]
    for cmd, mode, command in (("stop", "stopped", "humanai start"), ("off", "off", "humanai on --start")):
        rc, out = cli(root, cmd, timeout=180)
        assert rc == 0 and "owned processes remaining: 0" in out, out
        c = McpClient(root, env["a"])
        try:
            c.initialize()
            for name, args in (("context_get", {"query": "Orion"}), ("experience_record", {}), ("memory_get", {})):
                e, body = c.tool(name, args)
                assert e and err(body) == "disabled" and body["error"]["details"]["command"] == command, body
            rc, out = cli(root, "tool", "memory_search", '{"query": "Orion"}')
            assert rc == 3 and "disabled" in out, out
            time.sleep(2)
            assert not registry.alive(layout) and read_state(layout)["mode"] == mode
        finally:
            assert c.close() == 0
            c.assert_pure()
    rc, out = cli(root, "on")
    assert rc == 0 and read_state(layout)["mode"] == "stopped", out  # a pre-off `stopped` stays stopped


def _wait_idle_stop(env):
    wait_until(lambda: idle_stopped(env["layout"]), 120, "idle shutdown")


def test_ten_simultaneous_calls_after_idle_stop_one_start(env):
    root, layout = env["root"], env["layout"]
    write_settings(root, IDLE)
    rc, out = cli(root, "start")
    assert rc == 0, out
    _wait_idle_stop(env)

    def one(_):
        c = McpClient(root, env["a"])
        try:
            c.initialize()
            res = c.tool("memory_search", {"query": "Orion build server"}, timeout=180)
        finally:
            c.close(180)
        c.assert_pure()
        return res, "\n".join(c.stderr)
    with ThreadPoolExecutor(10) as ex:
        results = list(ex.map(one, range(10)))
    bad = [r for (e, r), _ in results if e]
    assert not bad, bad
    starters = [log for _, log in results if "on-demand start: daemon: ready" in log]
    assert len(starters) == 1, [log[-300:] for _, log in results]
    assert len(daemons(layout)) == 1 and read_state(layout)["last_start"]["kind"] == "on_demand"
    _wait_idle_stop(env)


def test_cli_command_starts_idle_stopped_stack_once(env):
    root, layout = env["root"], env["layout"]
    rc, out = cli(root, "tool", "memory_search", '{"query": "Orion"}')
    assert rc == 0 and out.count("on-demand start: daemon: ready") == 1, out
    assert json.JSONDecoder().raw_decode(out, out.index("{"))[0]["hits"], out
    rc, out = cli(root, "tool", "memory_search", '{"query": "Orion"}')
    assert rc == 0 and "on-demand start" not in out, out
    _wait_idle_stop(env)


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
def test_job_without_breakaway_reports_start_command(env):
    root, layout = env["root"], env["layout"]
    write_settings(root, NO_IDLE)
    out = env["base"] / "client-nobreak.json"
    job, proc = spawn_in_job([sys.executable, "-c", CLIENT, str(root), env["a"], str(out)], breakaway=False)
    try:
        wait_until(out.exists, 120, "client result")
        resp = json.loads(json.loads(out.read_text(encoding="utf-8"))["lines"][1])["result"]
        assert resp["isError"] and err(resp["structuredContent"]) == "unavailable", resp
        assert resp["structuredContent"]["error"]["details"]["command"] == "humanai start", resp
        assert not registry.alive(layout), "started something that would die with the client's job"
    finally:
        job.Close()
    proc.wait(30)


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
def test_on_demand_daemon_survives_client_job_kill(env):
    root, layout = env["root"], env["layout"]
    out = env["base"] / "client-break.json"
    job, proc = spawn_in_job([sys.executable, "-c", CLIENT, str(root), env["a"], str(out)], breakaway=True)
    try:
        wait_until(out.exists, 180, "client result")
        res = json.loads(out.read_text(encoding="utf-8"))
        resp = json.loads(res["lines"][1])["result"]
        assert not resp["isError"], resp
        alive_before = registry.alive(layout)
        assert daemons(layout) and any(e.role.startswith("neo4j") for e in alive_before)
    finally:
        job.Close()  # kill-on-close: the client and its bridge die, as when the coding client exits
    proc.wait(30)
    assert not psutil.pid_exists(res["bridge_pid"]) or psutil.Process(res["bridge_pid"]).status() == "zombie"
    time.sleep(3)
    assert all(e.process() for e in alive_before), "an on-demand started process died with the client's job"
    rc, out = cli(root, "tool", "memory_search", '{"query": "Orion"}')
    assert rc == 0 and "on-demand start" not in out, out
