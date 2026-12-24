"""WP-11 integration on an isolated native install: real Neo4j (canonical goals through the capture door), real
SQLite ledger, real controller + scheduler + local tool executor, real daemon across restarts. No mocks.
Run from PowerShell."""
import json
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from humanai.capture import CaptureService, Statement
from humanai.cognition import Controller, stimulus
from humanai.contracts import (ActStatus, Authorization, Goal, GoalStatus, GoalStep, MemoryKind, ReceiptKind, Scope,
                               SourceActor, StimulusKind)
from humanai.goals import GoalError, GoalService
from humanai.graph import GraphStore
from humanai.ledger import Ledger
from humanai.scheduler import Scheduler
from humanai.selfstate import SelfState
from humanai.settings import Layout, load

from conftest import cli

pytestmark = pytest.mark.integration
PY = sys.executable


def gstep(work: Path, code: str, **kw) -> GoalStep:
    return GoalStep(argv=[PY, "-c", code], cwd=str(work), roots=[str(work)], allowlist=[PY],
                    expected_output=kw.pop("out", "done"), **kw)


def mk(ns: str, desc: str, *, step=None, children=(), deps=(), status="active", **kw) -> Goal:
    now = datetime.now(timezone.utc)
    return Goal(id=uuid.uuid4(), version=1, description=desc, owner="user", namespace=ns, scope=Scope.project,
                authorization=Authorization.granted, priority=0.5, child_ids=list(children), depends_on=list(deps),
                success_criteria=[f"{desc} verified"], status=GoalStatus(status), step=step, created_at=now,
                updated_at=now, **kw)


@pytest.fixture
def stack(root, tmp_path):
    s, layout = load(root)
    with GraphStore.open(s, layout) as g:
        cap = CaptureService(s, g)
        led = Ledger(tmp_path / "ops.sqlite3")
        ctl = Controller(s, layout, led, capture=cap)
        sch = Scheduler(s, led, ctl, hold_reason=lambda: None, selfstate=SelfState(s, layout))
        clock = SimpleNamespace(now=None)
        svc = GoalService(s, Layout(tmp_path), cap, led, owner=sch.owner, controller=ctl, cancel=sch.cancel,
                          clock=lambda: clock.now or datetime.now(timezone.utc))
        ctl.goals = svc
        yield SimpleNamespace(s=s, g=g, cap=cap, led=led, ctl=ctl, sch=sch, svc=svc, clock=clock,
                              ns=f"goals-{uuid.uuid4().hex[:8]}")
        led.close()


def drive(st, rounds: int = 40) -> None:
    """Executive pass + one background cycle at a time until nothing changes."""
    for _ in range(rounds):
        changes = st.svc.advance()
        out = st.sch.tick(force=True)
        if st.sch._bg is not None:
            st.sch._bg.join(120)
        if not changes and not out["started"]:
            return
    raise AssertionError("goals did not settle")


def cur(st, g: Goal) -> Goal:
    return st.g.get_goal(g.namespace, list(Scope), str(g.id))


# ---------------- scenario 25: compound goal, forced failure, repair ----------------

def test_compound_goal_failure_blocks_downstream_then_repair_resumes(stack, work):
    st, d = stack, work / stack.ns
    d.mkdir()
    prep = st.svc.upsert(mk(st.ns, "prepare inputs", step=gstep(
        d, "open('counter.txt', 'a').write('x\\n'); open('prep.txt', 'w').write('ok')", produces=["prep.txt"])), None)
    a = st.svc.upsert(mk(st.ns, "build", step=gstep(d, "import sys; sys.exit(3)", requires=["prep.txt"]),
                         deps=[prep.id]), None)
    b = st.svc.upsert(mk(st.ns, "publish report", step=gstep(
        d, "open('b.txt', 'w').write('ok')", produces=["b.txt"],
        check=[PY, "-c", "assert open('b.txt').read() == 'ok'"]), deps=[a.id]), None)
    p = st.svc.upsert(mk(st.ns, "release", children=[prep.id, a.id, b.id],
                         step=gstep(d, "assert open('b.txt').read() == 'ok' and open('a.txt').read() == 'ok'")), None)
    drive(st)
    assert [cur(st, x).status for x in (prep, a, b, p)] == [GoalStatus.succeeded, GoalStatus.failed,
                                                             GoalStatus.blocked, GoalStatus.blocked]
    assert not (d / "b.txt").exists() and cur(st, b).run_ids == [] and cur(st, p).run_ids == []  # no side effects
    sb = st.svc.status(cur(st, b))
    assert not sb.ready and f"dependency {a.id} failed" in sb.reasons[0] and "repair" in sb.hints[0], sb
    assert "exit 3" in st.svc.status(cur(st, a)).reasons[0]

    # repair: a revised step for the failed goal; completed work is kept, nothing completed runs again
    fixed = cur(st, a).model_copy(update={"step": gstep(d, "open('a.txt', 'w').write('ok')", requires=["prep.txt"]),
                                          "status": GoalStatus.active})
    st.svc.upsert(fixed, cur(st, a).version)
    drive(st)
    assert [cur(st, x).status for x in (prep, a, b, p)] == [GoalStatus.succeeded] * 4
    assert (d / "counter.txt").read_text() == "x\n"  # the non-idempotent prep step ran exactly once
    assert len(cur(st, prep).run_ids) == 1 and len(cur(st, a).run_ids) == 2
    acts = st.led.acts(cur(st, b).run_ids[-1])  # step + completion check, both with exit-0 receipts
    assert [x["result"].receipt.exit_status for x in acts] == [0, 0]
    pr = st.led.acts(cur(st, p).run_ids[-1])  # the parent succeeded only after its own check ran
    assert len(pr) == 1 and pr[0]["result"].status == ActStatus.succeeded
    hist = st.g.goal_versions(st.ns, str(a.id))
    assert GoalStatus.failed in [h.status for h in hist] and hist[-1].version < cur(st, a).version  # kept, not rewritten
    for x in (prep, a, b):  # every run's episode was published to canonical memory
        assert st.led.get(cur(st, x).run_ids[-1])["publication"] == "published"

    # a bad child reference is a diagnosed error, not a false success
    ghost = uuid.uuid4()
    with pytest.raises(GoalError) as e:
        st.svc.upsert(mk(st.ns, "bad parent", children=[prep.id, ghost]), None)
    assert e.value.details["missing_child_ids"] == [str(ghost)] and st.g.get_goals(st.ns, [str(ghost)]) == {}

    # the plan_goal act advances a goal and records a plan receipt naming the goal version
    t, _ = st.led.submit(st.ns, "foreground", stimulus(StimulusKind.user_turn, st.ns, Scope.project, "advance"),
                         {"steps": [{"act": "plan_goal", "goal_id": str(p.id)}], "scopes": ["project"]})
    st.ctl.run(st.led.lease(t["id"], "fg", 30), "fg")
    (act,) = st.led.acts(t["id"])
    r = act["result"]
    assert r.status == ActStatus.succeeded and r.receipt.kind == ReceiptKind.plan, r
    assert r.receipt.ref == f"{p.id}@v{cur(st, p).version}" and "succeeded" in r.operation


# ---------------- commitments: due / event conditions, missed, once only ----------------

def commit(st, content: str, due=None, tags=()) -> str:
    stmt = Statement(content=content, scope=Scope.project, occurred_at=datetime.now(timezone.utc),
                     kind=MemoryKind.prospective, source_actor=SourceActor.user, tags=list(tags), valid_from=due)
    ack = st.cap.remember(st.ns, stmt, f"{st.ns}:{content}")
    assert ack.committed, ack
    return ack.memory_id


def test_commitments_are_delivered_once_with_conditions(stack, work):
    st, now = stack, datetime.now(timezone.utc)
    st.clock.now, st.svc.started_at = now, now
    missed = commit(st, "send the weekly summary", due=now - timedelta(hours=1))
    soon = commit(st, "check this project's test results", due=now + timedelta(minutes=2))
    gone = commit(st, "call the vendor", due=now - timedelta(hours=1))
    assert st.cap.delete(st.ns, gone, f"{st.ns}:del").committed  # cancelled by the user before delivery
    d = work / st.ns
    d.mkdir()
    g = st.svc.upsert(mk(st.ns, "nightly build", step=gstep(d, "pass")), None)
    event = commit(st, "tell me when the nightly build is done", tags=[f"when:goal:{g.id}:succeeded"])

    def mine():
        return [n for n in st.svc.notifications() if n["namespace"] == st.ns]
    st.svc.check_commitments()
    assert [(n["memory_id"], n["label"]) for n in mine()] == [(missed, "missed")]
    assert st.svc.hold() is not None and "due within" in st.svc.hold()  # `soon` holds idle shutdown
    st.clock.now = now + timedelta(minutes=3)
    drive(st)  # the goal succeeds -> its event condition fires
    st.svc.check_commitments()
    got = {n["memory_id"]: n for n in mine()}
    assert set(got) == {missed, soon, event} and gone not in got
    assert got[soon]["label"] == "due" and got[event]["condition"] == f"goal {g.id} is succeeded"
    # a restarted service (new process start time) on the same ledger delivers nothing again
    again = GoalService(st.s, st.svc.layout, st.cap, st.led, owner="restarted", controller=st.ctl,
                        started_at=now + timedelta(minutes=4), clock=lambda: now + timedelta(minutes=5))
    assert [n for n in again.check_commitments() if n["namespace"] == st.ns] == []
    assert len(mine()) == 3
    for mid in (missed, soon, event):
        t = st.led.find(f"commitment:{mid}")
        assert t["state"] == "succeeded" and t["publication"] == "published"
        assert [r.kind for r in st.led.receipts(t["id"])] == [ReceiptKind.message_delivery]


def test_a_reworded_commitment_is_not_delivered_twice_and_a_closed_one_never(stack):
    st, now = stack, datetime.now(timezone.utc)
    st.clock.now, st.svc.started_at = now, now
    a = commit(st, "send the invoice", due=now - timedelta(minutes=5))
    closed = commit(st, "book the room", due=now + timedelta(minutes=1))

    def mine():
        return [n["memory_id"] for n in st.svc.notifications() if n["namespace"] == st.ns]
    st.svc.check_commitments()
    assert mine() == [a]
    scopes = [Scope.project]
    b = st.cap.correct(st.ns, scopes, a, "send the May invoice", 1, f"{st.ns}:b").memory_id
    c = st.cap.correct(st.ns, scopes, b, "send the May invoice to Priya", 1, f"{st.ns}:c").memory_id
    st.cap.correct(st.ns, scopes, closed, "room no longer needed", 1, f"{st.ns}:x", close="cancelled")
    st.clock.now = now + timedelta(minutes=3)
    st.svc.check_commitments()
    assert mine() == [a]  # same due date, reworded twice: already delivered
    assert not {f"commitment {i}" for i in (a, b, c, closed)} & set(st.svc.pending(timedelta(days=1)))
    d = st.cap.correct(st.ns, scopes, c, "send the June invoice", 1, f"{st.ns}:d", due_at=now + timedelta(minutes=4)).memory_id
    st.clock.now = now + timedelta(minutes=5)
    st.svc.check_commitments()
    assert mine() == [a, d]  # moved to a new date: delivered at the new date


# ---------------- through the real daemon, across restarts ----------------

def tool(root: Path, name: str, body: dict) -> dict:
    rc, out = cli(root, "tool", name, json.dumps(body, default=str))
    return json.loads(out[out.index("{"):out.rindex("}") + 1])


def status(root: Path) -> dict:
    rc, out = cli(root, "status")
    assert rc == 0, out
    return json.loads([x for x in out.splitlines() if '"status_json"' in x][0])["status_json"]


def wait_for(pred, timeout: float = 90, what: str = ""):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if v := pred():
            return v
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


# Recording two commitments plus a graceful stop (Neo4j) measured ~17 s; 4 s raced the stop (decisions.md incident).
MISSED_DUE_SECONDS = 45


def test_daemon_goal_tools_and_missed_commitment_across_restart(root, work):
    s, layout = load(root)
    d = work / f"daemon-{uuid.uuid4().hex[:6]}"
    d.mkdir()
    code, out = cli(root, "start")
    assert code == 0 and "daemon: ready" in out, out
    try:
        g = mk("ignored", "daemon goal", step=gstep(d, "open('done.txt', 'w').write('ok')", produces=["done.txt"]))
        body = tool(root, "goal_upsert", {"goal": g.model_dump(mode="json")})
        assert body["version"] >= 1, body  # current version (the executive may already have linked a run)
        st = wait_for(lambda: (x := tool(root, "goal_status", {"goal_id": str(g.id)}))["goal"]["status"] == "succeeded"
                      and x, what="the daemon to run the goal step")
        assert not st["ready"] and (d / "done.txt").read_text() == "ok" and st["goal"]["run_ids"], st
        stale = tool(root, "goal_upsert", {"goal": g.model_dump(mode="json"), "expected_version": 1})
        assert stale["error"]["code"] == "version_conflict", stale
        bad = mk("x", "bad parent", children=[uuid.uuid4()])
        err = tool(root, "goal_upsert", {"goal": bad.model_dump(mode="json")})["error"]
        assert err["code"] == "invalid_argument" and err["details"]["missing_child_ids"] == [str(bad.child_ids[0])]
        now = datetime.now(timezone.utc)
        missed_due = now + timedelta(seconds=MISSED_DUE_SECONDS)  # must fall after the stop below
        for content, due in (("review the release notes", now + timedelta(minutes=10)),
                             ("rotate the build logs", missed_due)):
            rec = tool(root, "experience_record", {"event": {
                "content": content, "occurred_at": now.isoformat(), "source_actor": "user",
                "kind_hint": "prospective", "due_at": due.isoformat()}, "idempotency_key": f"c-{uuid.uuid4()}"})
            assert rec["memory_ids"], rec
        missed_id = rec["memory_ids"][0]
        assert any(h.startswith("commitments:") for h in status(root)["holds"]), status(root)["holds"]
    finally:
        code, out = cli(root, "stop")
        assert "owned processes remaining: 0" in out, out
    assert datetime.now(timezone.utc) < missed_due, "the stack took too long to stop: the commitment came due while running"

    def delivered():
        f = layout.notifications_file
        return [n for n in (json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip())
                if n.get("memory_id") == missed_id] if f.exists() else []
    time.sleep(max(0.0, (missed_due + timedelta(seconds=1) - datetime.now(timezone.utc)).total_seconds()))
    assert delivered() == []  # it came due while the stack was stopped
    try:
        for restart in range(2):
            code, out = cli(root, "start")
            assert code == 0 and "daemon: ready" in out, out
            wait_for(delivered, what="the missed commitment")
            time.sleep(3 * s.goals.check_seconds + 1)  # several more passes: never repeated
            got = delivered()
            assert len(got) == 1 and got[0]["label"] == "missed", got
            code, out = cli(root, "stop")
            assert "owned processes remaining: 0" in out, out
    finally:
        cli(root, "stop")
        code, out = cli(root, "start", "--neo4j-only")  # leave the session fixture as it found it
        assert code == 0, out
