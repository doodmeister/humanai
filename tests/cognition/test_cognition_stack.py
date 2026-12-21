"""WP-10 integration on an isolated native install: real local tool executor, real SQLite ledger, real Neo4j via
capture, real daemon. No mocks. Run from PowerShell.
"""
import hashlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from humanai.capture import CaptureService
from humanai.cognition import Controller, stimulus
from humanai.cognition import tools as T
from humanai.contracts import ActStatus, EpistemicStatus, Scope, StimulusKind, TaskState
from humanai.graph import GraphStore
from humanai.ledger import Ledger
from humanai.lifecycle import registry
from humanai.scheduler import Scheduler
from humanai.selfstate import SelfState
from humanai.settings import load

from conftest import cli

pytestmark = pytest.mark.integration
PY = sys.executable
NOT_ALLOWED = ["cmd", "/c", "echo"] if sys.platform == "win32" else ["sh", "-c", "echo"]  # exists on the host
CHILD = Path(__file__).with_name("kill_child.py")


def grant(work: Path) -> dict:
    return {"roots": [str(work)], "allowlist": [PY]}


def step(work: Path, code: str, **kw) -> dict:
    return {"act": "execute_authorized_task", "argv": [PY, "-c", code], "cwd": str(work), "grant": grant(work), **kw}


def submit(led: Ledger, ns: str, steps: list[dict], origin: str = "foreground", idempotent: bool = True) -> dict:
    t, _ = led.submit(ns, origin, stimulus(StimulusKind.authorized_task, ns, Scope.project, f"{len(steps)} step(s)"),
                      {"steps": steps, "scopes": ["project"]}, idempotent=idempotent, max_attempts=3)
    return t


def memories(g: GraphStore, ns: str) -> list[dict]:
    rs = g.driver.execute_query("MATCH (m:Memory {namespace: $n}) RETURN m.id AS id, m.lifecycle AS lc", {"n": ns},
                                database_=g.database).records
    return [dict(r) for r in rs if r["lc"] != "deleted"]


# ---------------- tool executor ----------------

def test_tool_executor_confines_runs_and_records_receipts(root, work, tmp_path):
    s, layout = load(root)
    g = T.Grant((str(work),), (PY,))
    for bad, why in (("python -c pass", "argument arrays"), ([], "argument arrays"),
                     (NOT_ALLOWED, "allowlist"), ([PY, "-c", "pass"], "working directory")):
        with pytest.raises(T.ToolDenied, match=why):
            T.run(s, layout, bad, tmp_path if why == "working directory" else work, g)
    with pytest.raises(T.ToolDenied, match="exceeds the tools policy"):
        T.run(s, layout, [PY, "-c", "pass"], work, T.Grant((str(tmp_path),), (PY,)))
    r = T.run(s, layout, [PY, "-c", "import sys; print('hello'); print('warn', file=sys.stderr)"], work, g)
    assert (r.status, r.exit_status, r.stdout.strip(), r.stderr.strip()) == ("exited", 0, "hello", "warn")
    assert r.output_hash == hashlib.sha256((r.stdout + "\0" + r.stderr).encode()).hexdigest()  # stdout NUL stderr
    assert T.run(s, layout, [PY, "-c", "raise SystemExit(3)"], work, g).exit_status == 3

    t0 = time.monotonic()
    r = T.run(s, layout, [PY, "-c", "import time; time.sleep(60)"], work, g, timeout=1)
    assert r.status == "timeout" and r.exit_status is None and time.monotonic() - t0 < 15
    assert not psutil.pid_exists(r.pid) or psutil.Process(r.pid).status() == psutil.STATUS_ZOMBIE

    cancel, seen = threading.Event(), []

    def watch():  # while it runs, the child is in the ownership registry (so `off` can stop it)
        for _ in range(100):
            seen.extend(e.role for e in registry.load(layout) if e.role == "tool")
            if seen:
                break
            time.sleep(0.05)
        cancel.set()
    threading.Thread(target=watch).start()
    r = T.run(s, layout, [PY, "-c", "import time; time.sleep(60)"], work, g, cancel=cancel)
    assert r.status == "cancelled" and seen == ["tool"]
    assert not [e for e in registry.load(layout) if e.role == "tool"]  # gone from the registry afterwards


def test_eleventh_tool_action_stops_the_cycle(root, work, tmp_path):
    s, layout = load(root)
    led = Ledger(tmp_path / "ops.sqlite3")
    t = submit(led, "budget", [step(work, "pass")] * (s.budget.max_tool_actions + 1))
    t = led.lease(t["id"], "o", 300)
    assert Controller(s, layout, led).run(t, "o") == TaskState.failed
    acts = [a["result"] for a in led.acts(t["id"])]
    assert [a.status for a in acts] == [ActStatus.succeeded] * s.budget.max_tool_actions + [ActStatus.failed]
    assert "budget exceeded: tool actions" in led.get(t["id"])["summary"]
    assert all(a.receipt.exit_status == 0 and a.receipt.output_hash for a in acts[:-1])
    t = submit(led, "budget", [step(work, "import time; time.sleep(0.4)")] * 4)
    t = led.lease(t["id"], "o", 300)
    t["payload"]["limits"] = {"max_seconds": 1}
    assert Controller(s, layout, led).run(t, "o") == TaskState.failed
    assert "budget exceeded" in led.get(t["id"])["summary"] or "timeout" in led.get(t["id"])["summary"]


# ---------------- kill at execution / publication boundaries, then restart (scenario 12) ----------------

@pytest.mark.parametrize("boundary, idempotent, state, runs, published", [
    ("executed", False, "interrupted", 1, 0),   # side effect happened, no receipt: uncertain, never blindly re-run
    ("executed", True, "succeeded", 2, 1),      # idempotent: requeued and re-run after restart
    ("act_recorded", False, "interrupted", 1, 1),  # receipt committed: execution finished, publication pending
    ("published", False, "succeeded", 1, 1),    # episode committed, ledger not yet marked: republish is a replay
])
def test_kill_and_restart_reconciles_without_duplicates(root, work, tmp_path, boundary, idempotent, state, runs,
                                                        published):
    s, layout = load(root)
    ns = f"kill-{boundary}-{idempotent}"
    marker = work / f"{ns}.txt"
    led_file = tmp_path / "ops.sqlite3"
    led = Ledger(led_file)
    t = submit(led, ns, [step(work, f"open(r'{marker}', 'a').write('run\\n')")], idempotent=idempotent)
    led.close()

    def child(b: str, tid: str | None) -> subprocess.CompletedProcess:
        return subprocess.run([PY, str(CHILD), str(root), str(led_file), b, *([tid] if tid else [])],
                              capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    killed = child(boundary, t["id"])
    assert killed.returncode == 9, killed.stderr[-2000:]
    after = child("none", t["id"])  # restart: reconcile, publish pending, run anything requeued
    assert after.returncode == 0, after.stderr[-2000:]
    child("none", None)  # a second restart changes nothing (idempotent reconciliation)

    led = Ledger(led_file)
    got = led.get(t["id"])
    assert got["state"] == state, got
    assert marker.read_text().count("run") == runs
    with GraphStore.open(s, layout) as g:
        eps = memories(g, ns)
        assert len(eps) == published, eps
        if published:
            assert got["publication"] == "published" and got["episode_id"] == eps[0]["id"]
            rec = g.get_memories(ns, [Scope.project], [eps[0]["id"]])[eps[0]["id"]]
            assert rec.epistemic_status == EpistemicStatus.tool_verified  # backed by the tool receipt
        else:
            assert got["publication"] == "not_applicable"
    if state == "interrupted":
        assert ("execution finished" in got["summary"]) == (boundary == "act_recorded")


# ---------------- scheduler: foreground preempts background; pause; stop ----------------

def test_foreground_is_served_during_a_background_cycle(root, work, tmp_path):
    s, layout = load(root)
    led = Ledger(tmp_path / "ops.sqlite3")
    with GraphStore.open(s, layout) as g:
        ctl = Controller(s, layout, led, capture=CaptureService(s, g))
        paused = []
        sch = Scheduler(s, led, ctl, hold_reason=lambda: "paused" if paused else None, selfstate=SelfState(s, layout))
        bg = submit(led, "sched", [step(work, "import time; time.sleep(0.5)")] * 6, origin="background")

        paused.append(1)
        assert sch.tick(force=True) == {"started": None, "why": "paused"}  # nothing scheduled while paused
        paused.clear()
        out = sch.tick(force=True)
        assert out["started"] == bg["id"] and "priority_tier" in out["selection"]["contributions"]
        assert led.get(bg["id"])["selection"]["policy_version"] == s.selfstate.policy_version
        while not led.acts(bg["id"]):
            time.sleep(0.05)
        assert sch.holds()["maintenance batch"]() and "running" in (sch.holds()["ledger tasks"]() or "")

        fg = submit(led, "sched", [step(work, "print('fg')")])
        t0 = time.monotonic()
        got = sch.run_foreground(fg["id"], wait=30)
        assert got["state"] == "succeeded" and time.monotonic() - t0 < 10
        sch._bg.join(30)
        b = led.get(bg["id"])
        assert b["state"] == "queued" and b["attempts"] == 0 and "preempted" in b["summary"]
        assert len(led.acts(bg["id"])) < 6  # it yielded mid-cycle

        assert sch.tick(force=True)["started"] == bg["id"]
        sch._bg.join(60)
        assert led.get(bg["id"])["state"] == "succeeded"
        assert [a["result"].status for a in led.acts(bg["id"])] == [ActStatus.succeeded] * 6  # no step repeated

        long = submit(led, "sched", [step(work, "import time; time.sleep(60)")], origin="background")
        assert sch.tick(force=True)["started"] == long["id"]
        while led.get(long["id"])["state"] != "running":
            time.sleep(0.05)
        time.sleep(0.5)
        t0 = time.monotonic()
        assert sch.stop(sch.clock() + 20) == [] and time.monotonic() - t0 < 15  # all workers ended
        assert led.get(long["id"])["state"] == "interrupted"
        assert sch.tick(force=True) == {"started": None, "why": "stopping"}
        assert not [e for e in registry.load(layout) if e.role == "tool"]


# ---------------- through the real daemon ----------------

def tool(root: Path, name: str, body: dict) -> dict:
    rc, out = cli(root, "tool", name, json.dumps(body))
    assert rc == 0, out
    return json.loads(out)


def led_state(layout, tid: str) -> str:
    led = Ledger(layout.ledger)
    try:
        return led.get(tid)["state"]
    finally:
        led.close()


def status(root: Path) -> dict:
    rc, out = cli(root, "status")
    assert rc == 0, out
    return json.loads([x for x in out.splitlines() if '"status_json"' in x][0])["status_json"]


def wait_for(pred, timeout: float = 60, what: str = ""):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if v := pred():
            return v
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def test_daemon_cognition_tools_and_outcome_publication(root, work):
    s, layout = load(root)
    code, out = cli(root, "start")
    assert code == 0 and "daemon: ready" in out, out
    led = Ledger(layout.ledger)  # the daemon's own ledger file (WAL: a second process may read and submit)
    bg = None
    try:
        # a background cycle in the daemon: picked up by the eligibility check, holds the stack up, shown in status
        n = s.budget.max_tool_actions  # within one cycle's tool cap; long enough to still run when stop comes
        bg = submit(led, "daemon-bg", [step(work, "import time; time.sleep(4)")] * n, origin="background")
        wait_for(lambda: led.get(bg["id"])["state"] == "running", what="daemon to start the background cycle")
        holds = " | ".join(status(root)["holds"])
        assert "ledger tasks: 1 running" in holds and "maintenance batch: background cycle running" in holds, holds
        # a foreground request is served while it runs; the background cycle yields (no attempt consumed)
        t0 = time.monotonic()
        r = tool(root, "cognition_request", {"objective": "what are we working on today?", "scope": "project"})
        st = tool(root, "cognition_status", {"task_id": r["task_id"]})
        assert st["state"] == r["state"] == "waiting" and "no reasoner" in st["summary"], st
        assert time.monotonic() - t0 < 30
        wait_for(lambda: "preempted" in (led.get(bg["id"])["summary"] or ""), what="background cycle to yield")
        assert len(led.acts(bg["id"])) < n
        # pause: the running background cycle yields and nothing is scheduled; resume picks it up again
        assert cli(root, "pause")[0] == 0
        wait_for(lambda: led.get(bg["id"])["state"] == "queued", what="background cycle to yield on pause")
        time.sleep(2.5)  # > two eligibility checks (1 s in this install)
        assert led.get(bg["id"])["state"] == "queued"
        assert status(root)["cognition"]["last_check"].get("why") == "paused"
        assert cli(root, "resume")[0] == 0
        wait_for(lambda: led.get(bg["id"])["state"] == "running", what="background cycle to resume")
        assert len(st["act_result_ids"]) >= 2  # retrieve_context (receipt) + respond (waiting)
        assert tool(root, "cognition_cancel", {"task_id": r["task_id"]})["state"] == "cancelled"
        body = {"run_id": "run-42", "result": {"outcome": "failure", "summary": "pytest failed: 2 tests",
                                               "exit_status": 1}, "idempotency_key": "run-42-outcome"}
        o1, o2 = tool(root, "outcome_record", body), tool(root, "outcome_record", body)
        assert o1["publication"] == "published" and o1["episode_id"] and not o1["replayed"]
        assert o2["replayed"] and o2["episode_id"] == o1["episode_id"] and o2["outcome_id"] == o1["outcome_id"]
        rec = tool(root, "memory_get", {"ids": [o1["episode_id"]]})["records"]
        assert len(rec) == 1 and "pytest failed" in rec[0]["content"]
        cog = status(root)["cognition"]
        assert cog["reasoner"] is None and cog["no_egress"] is False and cog["counts"]["cancelled"] >= 1
        assert cog["background_running"] and cog["last_check"], cog
    finally:
        code, out = cli(root, "stop")
        assert "owned processes remaining: 0" in out, out
        led.close()
    assert led_state(layout, bg["id"]) == "interrupted"  # stop ended the running cycle and killed its tool child
    assert not [e for e in registry.load(layout) if e.role == "tool"]
    code, out = cli(root, "start", "--neo4j-only")  # leave the session fixture as it found it
    assert code == 0, out
