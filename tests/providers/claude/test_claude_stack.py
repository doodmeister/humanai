"""WP-13 integration: the human-facing approval surfaces against a real daemon (isolated install, native Neo4j).

A waiting task and its pending request are put in the install's ops database (what an adapter run leaves when it
asks); then the real CLI and HTTP API resolve them. No provider is enabled in this install, so the resumed step
fails with "not enabled" and nothing executes. Run from PowerShell.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from humanai.auth import ProfileStore
from humanai.cognition import stimulus
from humanai.contracts import ClientKind, RequestKind, Scope, StimulusKind, TaskState
from humanai.daemon.client import ApiCallError, call
from humanai.embedding import model_dir
from humanai.ledger import Ledger
from humanai.providers.base import Store
from humanai.settings import load

pytestmark = pytest.mark.integration
ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    r = tmp_path_factory.mktemp("provider root ü")
    (r / "config").mkdir()
    lines = ["[neo4j]", f"bolt_port = {free_port()}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    lines += ["[daemon]", "tick_seconds = 1"]
    (r / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    s, layout = load(r)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))
    try:  # `off` even when setup fails half-way
        for cmd in (("install",), ("start",)):
            code, out = cli(r, *cmd)
            assert code == 0, out
        yield r
    finally:
        code, out = cli(r, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out


def waiting_task(root: Path, expiry: float = 900) -> tuple[str, str]:
    s, layout = load(root)
    led, store = Ledger(layout.ledger), Store(layout.ledger)
    try:
        step = {"act": "execute_authorized_task", "provider": "claude", "prompt": "x", "cwd": str(root),
                "grant": {"roots": [], "tools": []}}
        t, _ = led.submit(s.auth.default_namespace, "foreground",
                          stimulus(StimulusKind.authorized_task, s.auth.default_namespace, Scope.project, "x"),
                          {"steps": [step], "scopes": ["project"]}, idempotent=False,
                          state=TaskState.waiting_for_approval)
        q = store.add_request(RequestKind.approval, "Bash", "Bash: rm -rf build", "run-x", task_id=t["id"],
                              session_id="sess-x", key=uuid.uuid4().hex, tool_input={"command": "rm -rf build"},
                              expiry_seconds=expiry)
        return t["id"], str(q.id)
    finally:
        led.close()
        store.close()


def token(root: Path, roles: list[str]) -> str:
    s, layout = load(root)
    ps = ProfileStore(s, layout)
    p, _ = ps.create(ClientKind.claude_code, s.auth.default_namespace, list(Scope), roles, label=f"test:{roles}")
    return ps.read_token(str(p.profile_id))


def state(root: Path, tid: str, want: set[str], wait: float = 30) -> str:
    _, layout = load(root)
    led = Ledger(layout.ledger)
    try:
        deadline = time.time() + wait
        while (st := led.get(tid)["state"]) not in want and time.time() < deadline:
            time.sleep(0.2)
        return st
    finally:
        led.close()


def test_cli_and_http_resolve_only_as_operator(root):
    _, layout = load(root)
    tid, rid = waiting_task(root)
    code, out = cli(root, "status", "--pending")
    assert code == 0 and rid in out and "1 pending" in out, out
    companion = token(root, ["companion"])
    for path in (f"/v1/requests/{rid}/approve", f"/v1/requests/{rid}/reject"):
        with pytest.raises(ApiCallError) as e:
            call(layout, "POST", path, {}, token=companion)
        assert e.value.code == "scope_denied"
    st = call(layout, "POST", "/v1/tools/cognition_status", {"task_id": tid}, token=companion)
    assert st["state"] == "waiting_for_approval" and st["pending_request"]["id"] == rid  # MCP-visible
    code, out = cli(root, "reject", rid, "--reason", "not in this repo")
    assert code == 0, out
    body = json.loads(out)
    assert body["request"]["status"] == "rejected" and body["request"]["reason"] == "not in this repo"
    assert body["task_resumed"] is True
    assert state(root, tid, {"failed"}) == "failed"  # resumed; no provider enabled here, so nothing executed
    code, out = cli(root, "approve", rid)
    assert code == 1 and "already rejected" in out


def test_approve_resumes_and_expiry_rejects(root):
    tid, rid = waiting_task(root)
    code, out = cli(root, "approve", rid)
    assert code == 0 and json.loads(out)["request"]["status"] == "approved", out
    assert state(root, tid, {"failed"}) == "failed"
    _, layout = load(root)
    store = Store(layout.ledger)
    try:
        led = Ledger(layout.ledger)
        assert "not enabled" in led.get(tid)["summary"]  # resumed, refused before any provider run
        led.close()
        tid2, rid2 = waiting_task(root, expiry=1)
        assert state(root, tid2, {"failed"}) == "failed"  # the daemon tick expired it and woke the task
        r = store.request(rid2)
        assert r["status"] == "expired" and r["resolved_by"] == "expiry"
    finally:
        store.close()


def test_worker_profile_cannot_start_orchestrator_jobs(root):
    _, layout = load(root)
    with pytest.raises(ApiCallError) as e:
        call(layout, "POST", "/v1/tools/cognition_request", {"objective": "spawn another job"},
             token=token(root, ["worker"]))
    assert e.value.code == "scope_denied" and "worker" in str(e.value)
    out = call(layout, "GET", "/v1/status")
    assert out["providers"]["enabled"] == [] and out["providers"]["pending_requests"] == 0
