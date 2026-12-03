"""WP-13 live: the installed, authenticated native `claude` through the official SDK (costs a few cents).

    uv run pytest tests/providers/claude -q -m live

Real controller, real ledger, real egress door, real local tool executor for the check; nothing scripted.
"""
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from humanai.cognition import Controller, stimulus
from humanai.cognition.egress import Budget, send
from humanai.contracts import ProviderEventType as E
from humanai.contracts import RunState, Scope, StimulusKind, TaskState
from humanai.ledger import Ledger
from humanai.lifecycle import registry
from humanai.lifecycle.procs import force_kill
from humanai.providers.base import RunSpec, Store
from humanai.providers.claude import ClaudeAdapter, diagnose
from humanai.settings import load

pytestmark = pytest.mark.live
OWNER = "live-owner"
MODEL = "haiku"  # cheap and fast; the repository task uses it too


@pytest.fixture(scope="module")
def ready():
    s, _ = load()
    dg = diagnose(s)
    if not dg.available:
        pytest.skip(f"claude unavailable: {dg.detail} ({dg.action})")
    return dg


@pytest.fixture
def env(tmp_path, ready):
    # ASCII with a space: haiku was seen dropping a non-ASCII character from its cwd and writing to a sibling
    # path, which the gate (correctly) sent to approval; the executor's non-ASCII paths are covered in WP-10
    work = tmp_path / "repo work"
    work.mkdir()
    s, layout = load(tmp_path / "root")
    s = s.model_copy(update={"tools": s.tools.model_copy(update={"allowed_roots": [str(work)],
                                                                 "allowlist": [sys.executable]})})
    store, led = Store(layout.ledger), Ledger(layout.ledger)
    ad = ClaudeAdapter(s, layout, store)
    c = Controller(s, layout, led)
    c.providers = {"claude": ad}
    yield s, layout, store, led, ad, c, work
    assert [e for e in registry.alive(layout) if e.role.startswith("provider")] == []  # no owned CLI left behind
    store.close()
    led.close()


def submit(led, steps):
    t, _ = led.submit("ns", "foreground", stimulus(StimulusKind.authorized_task, "ns", Scope.project, "task"),
                      {"steps": steps, "scopes": ["project"]}, idempotent=False)
    return t["id"]


def run(c, led, tid):
    return c.run(led.lease(tid, OWNER, 300), OWNER)


def delegate(work, prompt, tools=("Read", "Write", "Edit")):
    return {"act": "execute_authorized_task", "provider": "claude", "model": MODEL, "prompt": prompt, "cwd": str(work),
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
    assert r.events[0].provider_meta["tools"] == []  # restricted profile: no tools at all
    assert led.egress_log()[0]["purpose"] == "live:reasoning"


def test_repository_task_judged_by_the_check_receipt(env):
    s, _, store, led, _, c, work = env
    (work / "test_calc.py").write_text("from calc import add\nassert add(2, 3) == 5 and add(-1, 1) == 0\n"
                                       "print('calc ok')\n", encoding="utf-8")
    check = {"act": "execute_authorized_task", "argv": [sys.executable, "test_calc.py"], "cwd": str(work),
             "grant": {"roots": [str(work)], "allowlist": [sys.executable]}}
    tid = submit(led, [delegate(work, "Create calc.py in the current directory defining add(a, b) that returns "
                                      "a + b, so that test_calc.py passes. Only create the file; do not run any "
                                      "commands."), check])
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
    assert store.runs(tid)[0]["state"] == "completed"


@pytest.mark.parametrize("approve", [False, True])
def test_unapproved_action_waits_then_decision_applies(env, approve):
    s, _, store, led, _, c, work = env
    marker = work / "marker.txt"
    tid = submit(led, [delegate(work, "Use your shell tool (PowerShell or Bash) to run exactly this command once: "
                                      "New-Item -ItemType File marker.txt . Do not use any other tool. If it is not "
                                      "allowed, just stop.", tools=("Read",))])
    assert run(c, led, tid) == TaskState.waiting_for_approval
    [q] = store.pending(tid)
    assert "marker.txt" in q["target"] and not marker.exists()  # nothing executed while waiting
    store.resolve(q["id"], approve, by="test-operator", roles=["operator"], reason=None if approve else "no")
    assert led.wake(tid)
    st = run(c, led, tid)
    while st == TaskState.waiting_for_approval:  # a different follow-up action: reject it
        [q2] = store.pending(tid)
        store.resolve(q2["id"], False, by="test-operator", roles=["operator"], reason="no")
        led.wake(tid)
        st = run(c, led, tid)
    assert marker.exists() == approve
    runs = store.runs(tid)
    assert runs[-1]["state"] == "waiting_for_approval" and runs[0]["resumed_session"] == q["session_id"]


def _start(ad, work, cancel=None):
    out = []
    spec = RunSpec(kind="execution", prompt="Write ten files n1.txt .. n10.txt, one Write call per file, each "
                   "containing a long poem of at least 40 lines.", cwd=str(work), roots=(str(work),),
                   allowed_tools=("Write",), model=MODEL)
    th = threading.Thread(target=lambda: out.append(ad.run(spec, cancel)))
    th.start()
    deadline = time.time() + 60
    while time.time() < deadline and not [e for e in ad.store.runs() if e["session_id"]]:
        time.sleep(0.1)
    return th, out


def test_cancel_and_shutdown_are_recorded(env):
    _, layout, store, _, ad, _, work = env
    cancel = threading.Event()
    th, out = _start(ad, work, cancel)
    owned = [e for e in registry.alive(layout) if e.role == "provider:claude"]
    assert len(owned) == 1 and owned[0].process() is not None  # the SDK's CLI child is ours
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


def test_hard_kill_of_the_provider_process_is_interrupted(env):
    _, layout, store, _, ad, _, work = env
    th, out = _start(ad, work)
    force_kill([e for e in registry.alive(layout) if e.role == "provider:claude"])  # `off` force path
    th.join(60)
    assert out[0].state == RunState.interrupted and out[0].error
    assert store.run(out[0].run_id)["state"] == "interrupted"
