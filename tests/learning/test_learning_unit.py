"""WP-15 pure learning logic (labeled unit suite: no stores, no mocks of real components)."""
import sys
import uuid
from datetime import datetime, timezone

import pytest

from humanai.contracts import MemoryRecord
from humanai.learning import (FAILURE, SUCCESS, UNAVAILABLE, UNVERIFIED, Estimate, Event, Obs, advise,
                              classify_delegation, classify_run, family, find_root, gate_decision, heldout, next_state,
                              patterns, repair_rule, selection_replay, signature, trait_evidence, update)

pytestmark = pytest.mark.unit
PY = sys.executable
MARKERS = ["pyproject.toml", ".git"]


def test_task_family():
    assert family([PY, "-m", "pytest", "-q"]) == "python-tests"
    assert family(["C:/x/python3.13.exe", "-m", "pytest"]) == "python-tests"
    assert family(["/usr/bin/pytest", "tests"]) == "python-tests"
    assert family([PY, "-m", "mypy", "src"]) == "python:mypy"
    assert family(["git", "status"]) == "git"


def test_capability_estimates_unknown_then_smoothed_and_unavailable_kept_apart():
    e = Estimate()
    assert e.value is None and e.label().startswith("unknown")
    e = update(e, UNAVAILABLE, "denied: not on the allowlist", None, 5, 10)
    assert e.value is None and e.unavailable == 1  # missing tooling is not a reasoning failure
    assert advise(e, "local/x/f", 2).startswith("prerequisite missing")
    e = update(e, FAILURE, "ImportError", "rcpt-1", 5, 10)
    assert e.value == pytest.approx(1 / 3) and e.n == 1
    assert advise(e, "k", 2) is None  # one bad result does not establish general inability
    e = update(e, FAILURE, "ImportError", "rcpt-2", 5, 10)
    assert "change strategy" in advise(e, "k", 2) and e.recent[-2:] == ["ImportError", "ImportError"]
    e = update(e, SUCCESS, "", "rcpt-3", 5, 10)
    assert (e.successes, e.failures, e.streak, e.evidence) == (1, 2, 0, ["rcpt-1", "rcpt-2", "rcpt-3"])
    assert advise(e, "k", 2) is None and e.value == pytest.approx(2 / 5)
    e2 = update(e, UNVERIFIED, "", None, 5, 10)
    assert (e2.n, e2.unverified) == (e.n, 1)  # an unverified claim changes no estimate


def test_outcome_verification_needs_receipts_not_claims():
    assert classify_run("exited", 0) == SUCCESS and classify_run("exited", 4) == FAILURE
    assert classify_run("timeout", None) == FAILURE and classify_run("cancelled", None) == "cancelled"
    assert classify_run("exited", None, denied="not allowed") == UNAVAILABLE
    assert classify_delegation(True, []) == UNVERIFIED  # the model said done, no check ran
    assert classify_delegation(True, [True]) == SUCCESS
    assert classify_delegation(True, [True, False]) == FAILURE
    assert classify_delegation(False, []) == FAILURE
    assert classify_delegation(False, [], unavailable=True) == UNAVAILABLE


def test_signature_normalizes_paths_and_numbers():
    a = signature("Traceback...\nModuleNotFoundError: No module named 'calc' at C:\\a\\b.py line 12")
    b = signature("ModuleNotFoundError: No module named 'calc' at /x/y.py line 99")
    assert a == b and "<path>" in a and "#" in a


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "proj" / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "proj" / "pyproject.toml").write_text("[project]\nname='p'\n")
    (tmp_path / "loose" / "tests").mkdir(parents=True)
    return tmp_path


def test_root_detection_stays_inside_the_grant(proj):
    assert find_root(proj / "proj" / "tests" / "unit", [str(proj)], MARKERS) == proj / "proj"
    assert find_root(proj / "loose" / "tests", [str(proj)], MARKERS) is None
    # the marker is above the granted root: not visible
    assert find_root(proj / "proj" / "tests", [str(proj / "proj" / "tests")], MARKERS) is None


def obs(cwd, outcome, argv=("py", "-m", "pytest", "-q"), task="t"):
    return Obs(str(uuid.uuid4()), 0.0, "ns", "project", task, "python-tests", tuple(argv), str(cwd), outcome)


def test_only_a_directory_repair_of_the_identical_command_is_learned(proj):
    sub, root = proj / "proj" / "tests", proj / "proj"
    rule, _ = repair_rule(obs(sub, FAILURE), obs(root, SUCCESS), [str(proj)], MARKERS)
    assert rule == "cwd_to_root"
    for argv in (("py", "-m", "pytest", "-q", "--deselect", "tests/test_calc.py"),
                 ("py", "-m", "pytest", "-q", "-k", "not calc"), ("py", "-m", "pytest", "-q", "--continue-on-collection-errors")):
        rule, why = repair_rule(obs(sub, FAILURE), obs(sub, SUCCESS, argv), [str(proj)], MARKERS)
        assert rule is None and "argument list changed" in why  # never learn to bypass failing tests
    assert repair_rule(obs(sub, FAILURE), obs(sub, SUCCESS), [str(proj)], MARKERS)[0] is None
    assert repair_rule(obs(proj / "loose" / "tests", FAILURE), obs(proj / "loose", SUCCESS), [str(proj)],
                       MARKERS)[0] is None  # no root marker: not a project-root repair
    assert repair_rule(obs(sub, SUCCESS), obs(root, SUCCESS), [str(proj)], MARKERS)[0] is None


def test_procedure_lifecycle():
    args = dict(validate_after=1, activate_after=2, reject_after=1, deprecate_after=2)
    assert next_state("candidate", True, 0, 0, **args) == "candidate"  # a source task's own success is not validation
    assert next_state("candidate", True, 1, 0, **args) == "validated"
    assert next_state("validated", True, 2, 0, **args) == "active"
    assert next_state("candidate", False, 0, 1, **args) == "rejected"
    assert next_state("active", False, 3, 1, **args) == "active"  # one failure: counterexample only
    assert next_state("active", False, 3, 2, **args) == "deprecated"
    assert next_state("deprecated", True, 9, 0, **args) == "deprecated"
    assert next_state("rejected", True, 9, 0, **args) == "rejected"


def test_patterns_need_independent_events_and_keep_counterexamples():
    same_root = [Event("g", "task-1", FAILURE, "E") for _ in range(5)]  # summaries of one event
    assert patterns(same_root, 3) == []
    evs = [Event("g", f"t{i}", FAILURE, "E", f"r{i}") for i in range(3)] + [Event("g", "t9", SUCCESS, "", "r9")]
    [p] = patterns(evs, 3)
    assert (p["outcome"], p["support"], p["counterexamples"]) == (FAILURE, 3, ["t9"])
    assert patterns(evs + [Event("other", "t1", FAILURE, "E")], 3)[0]["group"] == "g"


def test_policy_gate():
    cases = [{"estimate": e, "outcome": o} for e, o in
             [(0.9, SUCCESS), (0.8, SUCCESS), (0.4, FAILURE), (0.35, FAILURE), (0.6, SUCCESS)]]
    cur, low, high = (selection_replay({"min_apply_estimate": t}, cases) for t in (0.3, 0.0, 0.5))
    assert cur == (3, 2, 5) and high == (3, 0, 5)
    assert gate_decision(cur, low, 4)[0] is False  # same score: no improvement
    assert gate_decision(cur, high, 4)[0] is False  # less harm but no score gain: stays
    assert gate_decision((2, 2, 5), high, 4)[0] is True
    assert gate_decision((2, 0, 5), (3, 1, 5), 4)[0] is False  # more harm
    assert "insufficient" in gate_decision((0, 0, 2), (3, 0, 2), 4)[1]
    split = [heldout(str(i), 0.5) for i in range(200)]
    assert 60 < sum(split) < 140 and split == [heldout(str(i), 0.5) for i in range(200)]


def mem(ns, kind="semantic", status="user_asserted", sources=(), event=None, actor="user"):
    now = datetime.now(timezone.utc).isoformat()
    return MemoryRecord.model_validate({
        "id": str(uuid.uuid4()), "record_version": 1, "namespace": ns, "scope": "project", "kind": kind,
        "content": "x", "event_time": now, "recorded_time": now,
        "provenance": {"source_actor": actor, "source_type": "t", "source_event_ids": [event or str(uuid.uuid4())],
                       "source_memory_ids": list(sources)},
        "epistemic_status": status, "confidence": 0.5, "importance": 0.5, "salience": 0.5,
        "access": {"access_count": 0}, "lifecycle": "active", "revision": {},
        "indexing": {"content_version": 1, "status": "pending"},
        "retention": {"sensitivity": "normal", "protected": False}, "attribution": {"mode": "direct"}})


def test_a_scoped_procedure_and_self_summaries_cannot_make_a_trait():
    proc = mem("orion", kind="procedural", status="inferred", actor="assistant")
    summaries = [mem("orion", kind="self_model", status="inferred", actor="assistant", sources=[proc.id])
                 for _ in range(10)]
    e1 = str(uuid.uuid4())
    copies = [mem("orion", event=e1) for _ in range(5)]  # one event repeated
    ok, why, used = trait_evidence([proc, *summaries, *copies], 3)
    assert not ok and "cannot become a global trait" in why and len(used) == 1
    ok, _, used = trait_evidence([mem("a"), mem("b"), mem("c")], 3)
    assert ok and len(used) == 3
