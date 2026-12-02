"""WP-11 unit suite (labeled: an in-memory stand-in for the canonical goal store; runs are finished by hand on a
real SQLite ledger). The real-store path is in test_goals_stack.py."""
import sys
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from humanai.contracts import Authorization, Goal, GoalStatus, GoalStep, Scope, TaskState
from humanai.goals import GoalError, GoalService, assess, find_cycle
from humanai.graph import VersionConflict
from humanai.ledger import Ledger
from humanai.settings import Layout, load

pytestmark = pytest.mark.unit
PY = sys.executable
NS = "unit"
T0 = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)


class FakeStore:
    """Canonical goal store stand-in: optimistic versions like GraphStore.upsert_goal."""

    def __init__(self):
        self.goals: dict[str, Goal] = {}
        self.mems: dict = {}

    def upsert_goal(self, g: Goal, expected_version, key=None):
        cur = self.goals.get(str(g.id))
        if expected_version is None:
            if cur is not None:
                raise VersionConflict(str(g.id), cur.version)
        elif cur.version != expected_version:
            raise VersionConflict(str(g.id), cur.version)
        else:
            g = g.model_copy(update={"version": cur.version + 1})
        self.goals[str(g.id)] = g
        return SimpleNamespace(record_id=str(g.id), version=g.version)

    def get_goals(self, ns, ids):
        return {i: self.goals[i] for i in map(str, ids) if i in self.goals and self.goals[i].namespace == ns}

    def get_goal(self, ns, scopes, gid):
        return self.get_goals(ns, [gid]).get(str(gid))

    def goals_by_status(self, st, n):
        return sorted([g for g in self.goals.values() if g.status.value in st], key=lambda g: -g.priority)[:n]

    def get_memories(self, ns, scopes, ids):
        return {i: self.mems[i] for i in ids if i in self.mems}

    def active_commitments(self, n):
        return []


class FakeCapture:
    def __init__(self):
        self.store = FakeStore()

    def commit_goal(self, g, expected_version, key=None):
        return self.store.upsert_goal(g, expected_version, key)


@pytest.fixture
def env(tmp_path):
    s, _ = load(tmp_path)
    clock = SimpleNamespace(now=T0)
    led = Ledger(":memory:")
    svc = GoalService(s, Layout(tmp_path), FakeCapture(), led, owner="me", started_at=T0, clock=lambda: clock.now)
    return svc, led, clock, tmp_path


def step(work, code="pass", **kw) -> GoalStep:
    return GoalStep(argv=[PY, "-c", code], cwd=str(work), roots=[str(work)], allowlist=[PY],
                    expected_output=kw.pop("expected_output", "done"), **kw)


def mk(desc, *, step=None, children=(), deps=(), status="active", auth="granted", **kw) -> Goal:
    return Goal(id=uuid.uuid4(), version=1, description=desc, owner="user", namespace=NS, scope=Scope.project,
                authorization=Authorization(auth), priority=kw.pop("priority", 0.5), child_ids=list(children),
                depends_on=list(deps), success_criteria=[f"{desc} verified"], status=GoalStatus(status), step=step,
                created_at=T0, updated_at=T0, **kw)


def runs(svc, g) -> list[dict]:
    return [svc.ledger.get(r) for r in svc.store.goals[str(g.id)].run_ids]


def cur(svc, g) -> Goal:
    return svc.store.goals[str(g.id)]


def finish(led, task_id, state: TaskState, summary="done"):
    assert led.lease(task_id, "worker", 30) is not None
    assert led.complete(task_id, "worker", state, summary)


# ---------------- validation ----------------

def test_upsert_diagnoses_bad_references_cycles_and_executive_fields(env):
    svc, *_ , work = env
    a = svc.upsert(mk("a", step=step(work)), None)
    ghost = uuid.uuid4()
    with pytest.raises(GoalError, match=str(ghost)) as e:
        svc.upsert(mk("parent", children=[a.id, ghost]), None)
    assert e.value.details == {"missing_child_ids": [str(ghost)], "missing_dependency_ids": []}
    with pytest.raises(GoalError, match="missing_dependency|dependency"):
        svc.upsert(mk("b", step=step(work), deps=[ghost]), None)
    b = svc.upsert(mk("b", step=step(work), deps=[a.id]), None)
    with pytest.raises(GoalError, match="cycle") as e:  # a -> b -> a
        svc.upsert(cur(svc, a).model_copy(update={"depends_on": [b.id]}), cur(svc, a).version)
    assert e.value.details["cycle"][0] == e.value.details["cycle"][-1] == str(a.id)
    for st in ("succeeded", "failed"):
        with pytest.raises(GoalError, match="verified outcomes"):
            svc.upsert(cur(svc, a).model_copy(update={"status": GoalStatus(st)}), cur(svc, a).version)
    forged = svc.upsert(mk("c", step=step(work), run_ids=["forged"]), None)
    assert "forged" not in forged.run_ids and len(forged.run_ids) == 1  # runs are linked by the executive only
    with pytest.raises(GoalError, match="does not exist"):
        svc.upsert(mk("d"), 3)
    assert find_cycle(mk("e"), lambda x: None) is None


# ---------------- ready / blocked ----------------

def test_assess_gives_reasons_and_unblock_hints(env, tmp_path):
    svc, *_ = env
    dep_failed = mk("dep", status="failed")
    g = mk("g", step=step(tmp_path), deps=[dep_failed.id])
    a = assess(g, {str(dep_failed.id): dep_failed}, None, T0, {})
    assert not a.ready and a.hard and "failed" in a.reasons[0] and "repair" in a.hints[0]
    a = assess(mk("p", children=[uuid.uuid4()]), {}, None, T0, {})
    assert a.hard and "missing or deleted" in a.reasons[0] and "child_ids" in a.hints[0]
    a = assess(mk("auth", step=step(tmp_path), auth="pending"), {}, None, T0, {})
    assert a.hard and "authorization is pending" in a.reasons[0]
    a = assess(mk("src", step=step(tmp_path)), {}, None, T0, {"m1": "disputed"})
    assert a.hard and "disputed" in a.reasons[0] and "memory_correct" in a.hints[0]
    a = assess(mk("later", step=step(tmp_path), due_at=T0 + timedelta(hours=1)), {}, None, T0, {})
    assert not a.ready and not a.hard and "not due until" in a.reasons[0]
    a = assess(mk("pre", step=step(tmp_path, requires=["input.txt"])), {}, None, T0, {})
    assert a.hard and "precondition" in a.reasons[0]
    (tmp_path / "input.txt").write_text("x")
    assert assess(mk("pre", step=step(tmp_path, requires=["input.txt"])), {}, None, T0, {}).ready
    dep_running = mk("dep2")
    a = assess(mk("w", step=step(tmp_path), deps=[dep_running.id]), {str(dep_running.id): dep_running}, None, T0, {})
    assert not a.ready and not a.hard and "waiting for dependency" in a.reasons[0]
    assert assess(mk("p2", status="paused", step=step(tmp_path)), {}, None, T0, {}).reasons == ["paused by the user"]


# ---------------- the executive ----------------

def test_failed_prerequisite_blocks_downstream_then_repair_resumes(env):
    svc, led, clock, work = env
    prep = svc.upsert(mk("prep", step=step(work, "prep")), None)  # non-idempotent, completes first
    a = svc.upsert(mk("a", step=step(work, "fail"), deps=[prep.id]), None)
    b = svc.upsert(mk("b", step=step(work, "write b"), deps=[a.id]), None)
    p = svc.upsert(mk("parent", step=step(work, "check"), children=[prep.id, a.id, b.id]), None)
    (r,) = runs(svc, prep)
    assert runs(svc, a) == runs(svc, b) == runs(svc, p) == []  # only the ready step was queued
    finish(led, r["id"], TaskState.succeeded)
    svc.advance()
    (ra,) = runs(svc, a)
    finish(led, ra["id"], TaskState.failed, "execute_authorized_task failed: exit 1")
    svc.advance()
    assert [cur(svc, x).status for x in (prep, a, b, p)] == [GoalStatus.succeeded, GoalStatus.failed,
                                                              GoalStatus.blocked, GoalStatus.blocked]
    assert runs(svc, b) == [] and runs(svc, p) == []  # no downstream side effects
    st = svc.status(cur(svc, b))
    assert not st.ready and f"dependency {a.id} failed" in st.reasons[0] and "repair" in st.hints[0]
    # repair: a revised step, re-activated -> resumes; the completed non-idempotent prep step is not re-run
    fixed = cur(svc, a).model_copy(update={"step": step(work, "fixed"), "status": GoalStatus.active})
    svc.upsert(fixed, cur(svc, a).version)
    ra2 = runs(svc, a)[-1]
    assert ra2["id"] != ra["id"] and ra2["payload"]["steps"][0]["argv"][-1] == "fixed"
    finish(led, ra2["id"], TaskState.succeeded)
    svc.advance()
    assert cur(svc, b).status == GoalStatus.active and len(runs(svc, b)) == 1
    finish(led, runs(svc, b)[0]["id"], TaskState.succeeded)
    svc.advance()
    assert cur(svc, p).status == GoalStatus.active  # not succeeded until its own check passes
    finish(led, runs(svc, p)[0]["id"], TaskState.succeeded)
    svc.advance()
    assert [cur(svc, x).status for x in (prep, a, b, p)] == [GoalStatus.succeeded] * 4
    assert len(runs(svc, prep)) == 1
    svc.advance()
    assert len(runs(svc, prep)) == len(runs(svc, p)) == 1  # succeeded goals are never re-run


def test_interrupted_run_blocks_instead_of_rerunning(env):
    svc, led, clock, work = env
    g = svc.upsert(mk("deploy", step=step(work, "side effect")), None)
    (r,) = runs(svc, g)
    finish(led, r["id"], TaskState.interrupted, "cut off before its receipt was committed")
    svc.advance()
    svc.advance()
    assert cur(svc, g).status == GoalStatus.blocked and len(runs(svc, g)) == 1
    st = svc.status(cur(svc, g))
    assert "interrupted" in st.reasons[0] and "verify its side effects" in st.hints[0]
    svc.upsert(cur(svc, g).model_copy(update={"status": GoalStatus.active}), cur(svc, g).version)
    assert len(runs(svc, g)) == 2  # an explicit re-activation by the user runs it again


def test_revised_step_invalidates_its_queued_run_and_pause_cancel(env):
    svc, led, clock, work = env
    g = svc.upsert(mk("g", step=step(work, "v1")), None)
    (old,) = runs(svc, g)
    svc.upsert(cur(svc, g).model_copy(update={"step": step(work, "v2")}), cur(svc, g).version)
    assert led.get(old["id"])["state"] == "cancelled"
    new = runs(svc, g)[-1]
    assert new["state"] == "queued" and new["payload"]["steps"][0]["argv"][-1] == "v2"
    svc.upsert(cur(svc, g).model_copy(update={"status": GoalStatus.paused}), cur(svc, g).version)
    assert led.get(new["id"])["state"] == "cancelled" and len(runs(svc, g)) == 2
    child = svc.upsert(mk("child", step=step(work, "c")), None)
    parent = svc.upsert(mk("parent", children=[child.id]), None)
    svc.upsert(cur(svc, parent).model_copy(update={"status": GoalStatus.cancelled}), cur(svc, parent).version)
    assert cur(svc, child).status == GoalStatus.cancelled
    assert led.get(runs(svc, child)[0]["id"])["state"] == "cancelled"


def test_conflicting_writes_are_serialized(env):
    svc, led, clock, work = env
    a = svc.upsert(mk("a", step=step(work, "a", produces=["shared.txt"]), priority=0.9), None)
    b = svc.upsert(mk("b", step=step(work, "b", produces=["shared.txt"]), priority=0.1), None)
    c = svc.upsert(mk("c", step=step(work, "c", produces=["other.txt"])), None)
    assert len(runs(svc, a)) == 1 and runs(svc, b) == [] and len(runs(svc, c)) == 1
    (work / "shared.txt").write_text("a")
    finish(led, runs(svc, a)[0]["id"], TaskState.succeeded)
    svc.advance()
    assert cur(svc, a).status == GoalStatus.succeeded and len(runs(svc, b)) == 1


def test_declared_output_must_exist_and_due_time_gates(env):
    svc, led, clock, work = env
    g = svc.upsert(mk("g", step=step(work, "x", produces=["never.txt"])), None)
    finish(led, runs(svc, g)[0]["id"], TaskState.succeeded)
    svc.advance()
    assert cur(svc, g).status == GoalStatus.failed  # exit 0 alone is not success
    later = svc.upsert(mk("check tomorrow", step=step(work), due_at=T0 + timedelta(hours=12)), None)
    assert runs(svc, later) == [] and svc.pending(timedelta(hours=13)) == [f"goal {later.id}"]
    clock.now = T0 + timedelta(hours=12, seconds=1)
    svc.advance()
    (r,) = runs(svc, later)
    assert r["stimulus"]["kind"] == "commitment_due"


def test_notification_file_is_written_once(env):
    svc, *_ , work = env
    note = {"id": "t1", "label": "due"}
    svc._append_once(note)
    svc._append_once(note)  # e.g. replay after a crash between the write and the ledger commit
    assert svc.notifications() == [note]
