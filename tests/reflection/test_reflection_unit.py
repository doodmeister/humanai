"""WP-16 pure reflection logic (labeled unit suite: no stores, no mocks of real components)."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from humanai.contracts import MemoryRecord
from humanai.learning import FAILURE, SUCCESS, UNAVAILABLE, Obs
from humanai.reflection import (DreamOut, IssueOut, can_support, choose, common_condition, dream_input, find_issues,
                                grounded, supported)
from humanai.settings import load

pytestmark = pytest.mark.unit
R = load()[0].reflection
SIG = "ModuleNotFoundError: No module named 'x'"


def ob(task, outcome=FAILURE, sig=SIG, at=0.0, ns="n", fam="python", cwd="/p", argv=("python", "a.py")):
    return Obs(f"o-{task}-{at}", at, ns, "project", task, fam, argv, cwd, outcome, 1 if outcome == FAILURE else 0,
               sig if outcome == FAILURE else "", f"rcpt-{task}")


def test_issues_are_failures_since_the_last_success_from_independent_tasks():
    runs = [ob("t1", at=1), ob("t2", at=2), ob("ok", SUCCESS, at=3), ob("t3", at=4), ob("t4", at=5)]
    assert find_issues(runs, 3) == []  # the success ended the first streak; two failures since
    runs.append(ob("t5", at=6))
    [i] = find_issues(runs, 3)
    assert i.tasks == {"t3", "t4", "t5"} and i.family == "python"
    assert find_issues([ob("t1", at=1), ob("t1", at=2), ob("t1", at=3)], 3) == []  # one task retried is not repetition
    assert find_issues([ob(f"u{k}", UNAVAILABLE, at=k) for k in range(5)], 3) == []  # missing tooling is not a cause
    other = [ob("a", at=1), ob("b", at=2, ns="m"), ob("c", at=3, fam="git")]
    assert find_issues(other, 2) == []  # different namespaces/families do not add up
    assert i.key == find_issues(runs + [ob("t6", at=7)], 3)[0].key  # same issue while failures accumulate


def test_common_condition_needs_a_shared_error():
    same = [ob("a", cwd="/p/tests"), ob("b", cwd="/p/tests"), ob("c", cwd="/p/tests")]
    cond = common_condition(same)
    assert cond == {"signature": SIG, "cwd": "/p/tests", "argv": "python a.py"} and supported(cond)
    mixed = [ob("a", sig="ValueError: bad"), ob("b", sig="ZeroDivisionError: division by zero"), ob("c")]
    cond = common_condition(mixed)
    assert "signature" not in cond and cond["cwd"] == "/p" and not supported(cond)  # context only: insufficient
    assert common_condition([ob("a", sig=""), ob("b", sig="")]) == {"cwd": "/p", "argv": "python a.py"}


def test_choose_one_unit_issue_first_model_units_only_when_allowed():
    issue = find_issues([ob("a", at=1), ob("b", at=2), ob("c", at=3)], 3)
    pub = {("n", "project"): (3, ["e1", "e2", "e3"])}
    u, _ = choose(issue, pub, True, R)
    assert u.kind == "issue" and u.needs_model and [r["receipt_id"] for r in u.args["runs"]] == ["rcpt-a", "rcpt-b", "rcpt-c"]
    u2, why = choose(issue, pub, False, R)
    assert u2 is None and "needs a model" in why  # supported issue but autonomous model calls off
    mixed = find_issues([ob("a", sig="E1", at=1), ob("b", sig="E2", at=2), ob("c", sig="E3", at=3)], 3)
    u3, _ = choose(mixed, pub, False, R)
    assert u3.kind == "issue" and not u3.needs_model  # the question path is local work
    u4, _ = choose([], pub, True, R)
    assert u4.kind == "dream" and u4.args["memory_ids"] == ["e1", "e2", "e3"]
    assert choose([], pub, False, R)[0] is None and choose([], {("n", "project"): (2, ["e1", "e2"])}, True, R)[0] is None
    # dedup keys move only with new evidence
    assert choose(issue, pub, True, R)[0].dedup == u.dedup
    more = find_issues([ob("a", at=1), ob("b", at=2), ob("c", at=3), ob("d", at=4)], 3)
    assert choose(more, pub, True, R)[0].dedup != u.dedup
    assert choose([], {("n", "project"): (5, ["x"])}, True, R)[0].dedup == u4.dedup  # 5 // 3 == 3 // 3
    assert choose([], {("n", "project"): (6, ["x"])}, True, R)[0].dedup != u4.dedup
    # evidence already reflected on is skipped, so one finished issue never blocks the next
    seen = {u.dedup}
    later = find_issues([ob("a", at=1), ob("b", at=2), ob("c", at=3), ob("x", at=4, ns="m"), ob("y", at=5, ns="m"),
                         ob("z", at=6, ns="m")], 3)
    u5, _ = choose(later, {}, True, R, seen.__contains__)
    assert u5.namespace == "m"
    u6, why = choose(issue, {}, True, R, seen.__contains__)
    assert u6 is None and "already reflected" in why


def test_model_output_is_schema_validated_and_grounded():
    IssueOut.model_validate({"supported": True, "condition": "c", "cited_receipts": ["r1"], "proposed_check": "p",
                             "next_step": "n"})
    with pytest.raises(Exception):
        IssueOut.model_validate({"supported": "maybe", "condition": "c"})
    with pytest.raises(Exception):
        DreamOut.model_validate({"hypothesis": "h"})
    assert grounded(["r1", "r2"], ["r1", "r2", "r3"], 2) is None
    assert "not in the evidence" in grounded(["r1", "r9"], ["r1", "r2"], 1)
    assert "at least 2" in grounded(["r1", "r1"], ["r1", "r2"], 2)  # repeating one citation is still one
    assert "at least 1" in grounded([], ["r1"], 1)


def mem(status="tool_verified", kind="episodic", tags=(), mode="direct", sources=(), at=None, lifecycle="active"):
    now = (at or datetime.now(timezone.utc)).isoformat()
    return MemoryRecord.model_validate({
        "id": str(uuid.uuid4()), "record_version": 1, "namespace": "n", "scope": "project", "kind": kind,
        "content": "x", "event_time": now, "recorded_time": now, "tags": list(tags),
        "provenance": {"source_actor": "tool", "source_type": "t", "source_event_ids": [str(uuid.uuid4())],
                       "source_memory_ids": [str(s) for s in sources]},
        "epistemic_status": status, "confidence": 0.5, "importance": 0.5, "salience": 0.5,
        "access": {"access_count": 0}, "lifecycle": lifecycle, "revision": {},
        "indexing": {"content_version": 1, "status": "pending"},
        "retention": {"sensitivity": "normal", "protected": False}, "attribution": {"mode": mode}})


def test_dreams_draw_only_on_lived_evidence():
    assert dream_input(mem()) and dream_input(mem("observed")) and dream_input(mem("user_asserted"))
    assert not dream_input(mem("hypothetical", mode="hypothetical", lifecycle="candidate"))
    assert not dream_input(mem("generated_summary", tags=["consolidation"]))
    assert not dream_input(mem("inferred", tags=["reflection"]))
    assert not dream_input(mem(tags=["dream", "hypothesis"]))
    assert not dream_input(mem(kind="semantic"))
    assert not dream_input(mem(mode="quoted"))


def test_only_later_tool_verified_evidence_not_derived_from_it_supports_a_hypothesis():
    t0 = datetime.now(timezone.utc)
    hyp = mem("hypothetical", kind="semantic", tags=["dream", "hypothesis"], mode="hypothetical", at=t0,
              lifecycle="candidate")
    later = t0 + timedelta(minutes=5)
    assert can_support(hyp, mem(at=later))[0]
    ok, why = can_support(hyp, mem("inferred", kind="self_model", tags=["reflection"], at=later))
    assert not ok and "not a tool-verified" in why  # re-reflecting is not validation
    ok, why = can_support(hyp, mem(tags=["reflection"], at=later))
    assert not ok and "derived" in why
    ok, why = can_support(hyp, mem(sources=[hyp.id], at=later))
    assert not ok and "derived" in why
    ok, why = can_support(hyp, mem(at=t0 - timedelta(minutes=5)))
    assert not ok and "predates" in why  # the observation it was dreamt from cannot confirm it


def test_queued_idle_units_do_not_hold_the_stack():
    from humanai.scheduler import Scheduler
    s = load()[0]
    q = [{"payload": {"idle_unit": "issue"}}, {"payload": {}}]
    led = SimpleNamespace(counts=lambda: {"publication_pending": 0}, queued=lambda o: q if o == "background" else [])
    sch = Scheduler(s, led, SimpleNamespace(reasoner=None), hold_reason=lambda: None)
    assert sch.holds()["ledger tasks"]() == "1 queued"  # only the non-reflection task
