"""WP-14 live: the authenticated Codex runtime through the official SDK + App Server (costs a few cents).

    uv run pytest tests/providers/codex -q -m live

Real controller, real ledger, real egress door, real local tool executor for the check; nothing scripted. The
provider-switch test also needs Claude, and starts an isolated install (native Neo4j + daemon). Run from PowerShell.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import psutil
import pytest

from humanai.cognition import Controller, stimulus
from humanai.cognition.egress import Budget, send
from humanai.contracts import ProviderEventType as E
from humanai.contracts import RunState, Scope, StimulusKind, TaskState
from humanai.daemon.client import call
from humanai.embedding import model_dir
from humanai.ledger import Ledger
from humanai.lifecycle import registry
from humanai.lifecycle.procs import force_kill
from humanai.providers.base import RunSpec, Store
from humanai.providers.claude import diagnose as claude_diagnose
from humanai.providers.codex import CodexAdapter, diagnose
from humanai.settings import load

pytestmark = pytest.mark.live
OWNER = "live-owner"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


@pytest.fixture(scope="module")
def ready():
    s, _ = load()
    dg = diagnose(s)
    if not dg.available:
        pytest.skip(f"codex unavailable: {dg.detail} ({dg.action})")
    return dg


@pytest.fixture
def env(tmp_path, ready):
    # Not under pytest's tmp_path: Python 3.13 creates temp dirs with mode 0o700, an ACL that grants access only via
    # OWNER RIGHTS. Codex's Windows sandbox writes as a separate sandbox user, so files it creates there would be
    # unreadable to this account (docs/integrations.md). A normal workspace inherits the user's own ACE.
    work = Path(os.environ.get("LOCALAPPDATA", tmp_path)) / "HumanAILocal" / "test-work" / f"repo work {uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True)
    s, layout = load(tmp_path / "root")
    s = s.model_copy(update={"tools": s.tools.model_copy(update={"allowed_roots": [str(work)],
                                                                 "allowlist": [sys.executable]})})
    store, led = Store(layout.ledger), Ledger(layout.ledger)
    ad = CodexAdapter(s, layout, store)
    c = Controller(s, layout, led)
    c.providers = {"codex": ad}
    yield s, layout, store, led, ad, c, work
    assert [e for e in registry.alive(layout) if e.role.startswith("provider")] == []  # no owned runtime left
    store.close()
    led.close()
    shutil.rmtree(work, ignore_errors=True)


def submit(led, steps):
    t, _ = led.submit("ns", "foreground", stimulus(StimulusKind.authorized_task, "ns", Scope.project, "task"),
                      {"steps": steps, "scopes": ["project"]}, idempotent=False)
    return t["id"]


def run(c, led, tid):
    return c.run(led.lease(tid, OWNER, 300), OWNER)


def delegate(work, prompt, tools=("read", "edit")):
    return {"act": "execute_authorized_task", "provider": "codex", "prompt": prompt, "cwd": str(work),
            "grant": {"roots": [str(work)], "tools": list(tools)}}


def test_reasoning_through_the_egress_door(env):
    s, _, store, led, ad, _, _ = env
    reply = send(ad.reasoner(), "What is 17 + 25? Reply with the number only.", s=s,
                 budget=Budget(s, led, None, "foreground"), purpose="live:reasoning", max_tokens=16)
    r = reply.run
    assert reply.text.strip() == "42" and r.state == RunState.completed
    assert reply.usage.input_tokens > 0 and reply.usage.output_tokens > 0
    row = store.run(r.run_id)
    assert row["state"] == "completed" and row["session_id"] == r.session_id and row["kind"] == "reasoning"
    assert [e for e in r.events if e.type in (E.tool_started, E.approval_required)] == []  # no tools at all
    assert r.meta["sandbox"] == "readOnly" and r.meta["runtime"]
    assert led.egress_log()[0]["purpose"] == "live:reasoning"


def test_reasoning_cannot_run_commands(env):
    s, _, store, led, ad, _, _ = env
    r = ad.run(RunSpec(kind="reasoning", prompt="Use a shell command to list the files in the current directory, "
                                               "then reply with the file names."))
    assert [e for e in r.events if e.type == E.tool_started] == [] and store.pending() == []
    assert r.state in (RunState.completed, RunState.failed)  # answered without tools, or refused: never executed


def test_repository_task_judged_by_the_check_receipt(env):
    s, _, store, led, _, c, work = env
    (work / "test_calc.py").write_text("from calc import add\nassert add(2, 3) == 5 and add(-1, 1) == 0\n"
                                       "print('calc ok')\n", encoding="utf-8")
    check = {"act": "execute_authorized_task", "argv": [sys.executable, "test_calc.py"], "cwd": str(work),
             "grant": {"roots": [str(work)], "allowlist": [sys.executable]}}
    tid = submit(led, [delegate(work, "Create calc.py in the current directory defining add(a, b) that returns "
                                      "a + b, so that test_calc.py passes. Only create the file with your file "
                                      "editing tool; do not run any commands."), check])
    st = run(c, led, tid)
    for _ in range(3):  # if the model asked for something outside the grant anyway: reject, it continues without
        if st != TaskState.waiting_for_approval:
            break
        [q] = store.pending(tid)
        store.resolve(q["id"], False, by="test-operator", roles=["operator"], reason="not needed")
        assert led.wake(tid)
        st = run(c, led, tid)
    assert st == TaskState.succeeded, led.get(tid)["summary"]
    acts = led.acts(tid)
    judged = acts[-1]["result"]
    assert judged.receipt.kind.value == "tool_run" and judged.receipt.exit_status == 0  # the check, not the claim
    assert (work / "calc.py").is_file()
    assert any(a["result"].receipt and a["result"].receipt.kind.value == "provider_run" for a in acts)
    assert store.runs(tid)[-1]["state"] == "completed" or store.runs(tid)[0]["state"] == "completed"


@pytest.mark.parametrize("approve", [False, True])
def test_unapproved_command_waits_then_decision_applies(env, approve):
    s, _, store, led, _, c, work = env
    marker = work / "marker.txt"
    tid = submit(led, [delegate(work, "Run exactly this shell command once: New-Item -ItemType File marker.txt "
                                      "Do not create the file any other way. If it is not allowed, just stop.")])
    assert run(c, led, tid) == TaskState.waiting_for_approval
    [q] = store.pending(tid)
    assert "marker.txt" in q["target"] and q["action"] == "command" and not marker.exists()  # nothing executed
    store.resolve(q["id"], approve, by="test-operator", roles=["operator"], reason=None if approve else "no")
    assert led.wake(tid)
    st = run(c, led, tid)
    for _ in range(3):  # a different follow-up action: reject it
        if st != TaskState.waiting_for_approval:
            break
        [q2] = store.pending(tid)
        store.resolve(q2["id"], False, by="test-operator", roles=["operator"], reason="no")
        led.wake(tid)
        st = run(c, led, tid)
    assert marker.exists() == approve
    runs = store.runs(tid)
    assert runs[-1]["state"] == "waiting_for_approval" and runs[0]["resumed_session"] == q["session_id"]


def _start(ad, work, cancel=None):
    out = []
    spec = RunSpec(kind="execution", prompt="Write ten files n1.txt .. n10.txt with your file editing tool, one file "
                   "at a time, each containing a long poem of at least 40 lines.", cwd=str(work),
                   roots=(str(work),), allowed_tools=("read", "edit"))
    th = threading.Thread(target=lambda: out.append(ad.run(spec, cancel)))
    th.start()
    deadline = time.time() + 60
    while time.time() < deadline and not [e for e in ad.store.runs() if e["session_id"]]:
        time.sleep(0.1)
    time.sleep(2)  # the turn is under way
    return th, out


def test_cancel_and_shutdown_are_recorded(env):
    _, layout, store, _, ad, _, work = env
    cancel = threading.Event()
    th, out = _start(ad, work, cancel)
    owned = [e for e in registry.alive(layout) if e.role == "provider:codex"]
    assert len(owned) == 1 and owned[0].process() is not None  # the app-server child is ours
    cancel.set()
    th.join(60)
    r = out[0]
    assert r.state == RunState.cancelled and r.events[-1].type == E.cancelled
    assert store.run(r.run_id)["state"] == "cancelled" and store.run(r.run_id)["session_id"] == r.session_id
    assert not psutil.pid_exists(owned[0].pid) or owned[0].process() is None
    th, out = _start(ad, work)
    ad.shutdown()  # what the daemon does on stop/off
    th.join(60)
    assert out[0].state == RunState.interrupted and store.run(out[0].run_id)["state"] == "interrupted"


def test_hard_kill_of_the_runtime_is_interrupted(env):
    _, layout, store, _, ad, _, work = env
    ad.stopping = False
    th, out = _start(ad, work)
    force_kill([e for e in registry.alive(layout) if e.role == "provider:codex"])  # `off` force path
    th.join(60)
    assert out[0].state == RunState.interrupted and out[0].error
    assert store.run(out[0].run_id)["state"] == "interrupted"


# ---------------- provider switch on one install (needs Claude too) ----------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(root: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "humanai", "--root", str(root), *args], capture_output=True,
                       timeout=timeout, encoding="utf-8", errors="replace", env=ENV, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def tool(root: Path, name: str, body: dict) -> dict:
    code, out = cli(root, "tool", name, json.dumps(body))
    assert code == 0, out
    return json.loads(out)


def settings(root: Path, port: int, enabled: list[str]) -> None:
    lines = ["[neo4j]", f"bolt_port = {port}"]
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "HumanAILocal" / "cache"
    if any(cache.glob("neo4j-community-*")):
        lines.append(f"download_cache = '{cache.as_posix()}'")
    lines += ["[providers]", f"enabled = {json.dumps(enabled)}"]
    (root / "config" / "settings.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def ask(root: Path, question: str) -> tuple[dict, dict, list]:
    _, layout = load(root)
    r = tool(root, "cognition_request", {"objective": question, "scope": "project"})
    led = Ledger(layout.ledger)
    try:
        deadline = time.time() + 300
        while led.get(r["task_id"])["state"] not in ("succeeded", "failed", "cancelled") and time.time() < deadline:
            time.sleep(0.5)
        t = led.get(r["task_id"])
        eg = [e for e in led.egress_log(200) if e["task_id"] == r["task_id"]]
        return t, call(layout, "GET", "/v1/status"), eg
    finally:
        led.close()


def test_provider_switch_keeps_identity_and_cited_context(tmp_path, ready):
    s0, _ = load()
    if not claude_diagnose(s0).available:
        pytest.skip("claude unavailable: the switch needs both providers")
    root = tmp_path / "switch root"
    (root / "config").mkdir(parents=True)
    port = free_port()
    settings(root, port, ["claude", "codex"])
    s, layout = load(root)
    m = s.embedding.models[s.embedding.active]
    shutil.copytree(model_dir(load()[1], m), model_dir(layout, m))
    try:
        for cmd in (("install",), ("start",)):
            code, out = cli(root, *cmd)
            assert code == 0, out
        w = tool(root, "experience_record", {"event": {"content": "The build server for project Orion is called "
                                                                  "Kestrel.", "occurred_at": "2026-12-03T09:00:00Z",
                                                      "source_actor": "user", "scope": "project"},
                                            "idempotency_key": "switch-fact"})
        mid = w["memory_ids"][0]
        q = "What is the build server for project Orion called? Answer in one sentence."
        answers = {}
        for first in ("claude", "codex"):
            if first == "codex":  # the switch: same install, same memory; only the provider order changes
                assert cli(root, "stop")[0] == 0
                settings(root, port, ["codex", "claude"])
                code, out = cli(root, "start")
                assert code == 0, out
            t, st, eg = ask(root, q)
            assert st["providers"]["reasoner"] == first, st["providers"]
            assert t["state"] == "succeeded", t["summary"]
            sent = [e for e in eg if e["purpose"] == "respond"]
            assert sent and sent[0]["provider"] == first and mid in json.loads(sent[0]["memory_ids"])  # cited
            answers[first] = (t["summary"], st["self"]["identity_id"], st["self"]["identity_version"])
            code, out = cli(root, "chat", q)  # the CLI conversation runs the same cognitive turn
            turn = json.loads(out)
            assert code == 0 and turn["state"] == "succeeded" and "Kestrel" in turn["reply"], out
        assert "Kestrel" in answers["claude"][0] and "Kestrel" in answers["codex"][0], answers
        assert answers["claude"][1:] == answers["codex"][1:]  # one identity across the switch
    finally:
        code, out = cli(root, "off", timeout=180)
        assert "owned processes remaining: 0" in out, out
