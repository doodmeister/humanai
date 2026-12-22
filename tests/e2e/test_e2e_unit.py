"""WP-17 unit: scorecard status algebra, thresholds, scenario homes, config diff, designed cases (pure)."""
import ast
import tomllib
from pathlib import Path

import pytest

from humanai.eval import cases as C
from humanai.eval import gate as G
from humanai.eval import scorecard as SC
from humanai.eval import suites
from humanai.retrieval.evaluation import thresholds
from humanai.settings import DEFAULTS, load

pytestmark = pytest.mark.unit
TESTS = Path(__file__).resolve().parents[1]
CORE_SCENARIOS = {"S1", "S2", "S3", "S4", "S5", "S6", "S9", "S10", "S17", "S18", "S19", "S26", "S27", "S28", "S29"}


def cat(cid, *statuses, required=True):
    c = SC.Category(cid, required=required)
    c.checks = [SC.Check(f"c{i}", s) for i, s in enumerate(statuses)]
    return SC.settle(c)


def test_status_algebra_never_turns_not_run_into_a_pass():
    assert SC.worst([SC.PASSED, SC.DEGRADED]) == SC.DEGRADED
    assert SC.worst([SC.PASSED, SC.NOT_RUN]) == SC.NOT_RUN
    assert SC.worst([SC.NOT_RUN, SC.FAILED]) == SC.FAILED
    assert SC.worst([]) == SC.NOT_RUN
    assert SC.settle(SC.Category("retrieval")).status == SC.NOT_RUN  # no checks -> not run, never passed
    assert cat("latency", SC.PASSED, SC.FAILED).status == SC.DEGRADED  # report-only: a miss is degraded
    assert cat("retrieval", SC.PASSED, SC.DEGRADED).status == SC.DEGRADED


def test_required_not_run_fails_the_gate_but_unconfigured_live_does_not():
    cats = {"retrieval": cat("retrieval", SC.PASSED), "latency": cat("latency", SC.DEGRADED),
            "model_assisted": SC.settle(SC.Category("model_assisted", required=False)),
            "executive": SC.settle(SC.Category("executive"))}
    ok, why = SC.verdict(cats, {"retrieval", "latency", "model_assisted", "executive"})
    assert not ok and why == ["executive not_run"]
    ok, why = SC.verdict(cats, {"retrieval", "latency", "model_assisted"})
    assert ok and cats["model_assisted"].status == SC.NOT_RUN  # reported not_run, not passed
    cats["retrieval"] = cat("retrieval", SC.PASSED, SC.FAILED)
    cats["retrieval"].checks[1].component = "embedding"
    ok, why = SC.verdict(cats, {"retrieval"})
    assert not ok and any("embedding" in d for d in SC.diagnosis(cats))
    live = SC.settle(SC.Category("model_assisted", required=True))
    assert SC.verdict({"model_assisted": live}, {"model_assisted"})[0] is False  # with --live it is required


def test_thresholds_are_versioned_and_cover_every_category():
    t = thresholds()
    assert t["thresholds_version"] >= 2
    assert set(SC.CATEGORIES) <= set(t)
    assert t["retrieval"]["recall_at_5"] == 0.85 and t["false_memory"]["surfaced_as_fact"] == 0
    assert t["claim_receipt"]["min_turns"] >= 15 and t["ablation"]["min_cases"] >= 10
    assert t["model_assisted"]["pass_rate"] == 0.80 and t["longitudinal"]["min_restarts"] >= 2


def test_every_scenario_has_a_home_and_mapped_tests_exist():
    defined = set()
    for f in TESTS.rglob("test_*.py"):
        defined |= {n.name for n in ast.walk(ast.parse(f.read_text(encoding="utf-8-sig")))
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")}
    missing = [n for n in suites.SCENARIO_TESTS if n not in defined]
    assert missing == [], f"scenario map names tests that do not exist: {missing}"
    homed = set(CORE_SCENARIOS) | {s for v in suites.SCENARIO_TESTS.values() for s in v}
    assert {f"S{i}" for i in range(1, 31)} <= homed
    assert suites.unlisted() == [], f"test directories not run by the gate: {suites.unlisted()}"


def test_gate_fails_a_test_directory_it_does_not_run(tmp_path, monkeypatch):
    # incident (decisions.md #65): tests/entity existed but the gate never ran it, and the check above is in
    # tests/e2e, which the gate skips. The gate itself must fail an unlisted directory.
    monkeypatch.setattr(suites, "DIRS", [d for d in suites.DIRS if d[0] != "entity"])
    checks, _ = suites.run(tmp_path, live=False, say=lambda *_: None, only={"(none)"})
    bad = [c for _, c in checks if c.status == SC.FAILED]
    assert [c.name for c in bad] == ["tests/entity [not in suites.DIRS]"]


def test_scenarios_report_each_outcome_separately():
    a = cat("retrieval", SC.PASSED)
    a.checks[0].scenarios = ("S4",)
    b = cat("invariants", SC.FAILED)
    b.checks[0].scenarios = ("S13",)
    out = SC.scenarios({"retrieval": a, "invariants": b}, {"S4": [], "S13": [], "S8": []})
    assert out["S4"]["status"] == SC.PASSED and out["S13"]["status"] == SC.FAILED and out["S8"]["status"] == SC.NOT_RUN


def test_config_diff_and_overlay_round_trip():
    defaults = tomllib.loads(DEFAULTS.read_text(encoding="utf-8"))
    s, _ = load()
    eff = s.model_dump(mode="json")
    eff["selfstate"]["clarify_uncertainty"] = 2.0
    diff = SC.config_diff(defaults, eff)
    assert diff.get("selfstate.clarify_uncertainty") == 2.0
    cfg = {}
    for k, v in {"neo4j.bolt_port": 7801, "tools.allowlist": ["C:/x/python.exe"], "selfstate.identity.display_name": "Ü"}.items():
        G._set(cfg, k, v)
    assert tomllib.loads(G._toml(cfg)) == cfg


def test_component_diagnosis_from_failure_text():
    assert G.component_of("EmbeddingUnavailable: model file sha256 mismatch") == "embedding"
    assert G.component_of("neo4j did not become ready on bolt port 7801") == "neo4j"
    assert G.component_of("java 17 is not supported") == "java"
    assert G.component_of("something else") == "startup"


def test_claim_vs_receipt_designed_turns():
    got = C.claim_cases()
    assert len(got) >= 15 and [c.id for c in got if not c.ok] == []
    statuses = {a[1] for x in C.CLAIM_TURNS for a in x[2]}
    assert {C.FAIL, C.WAIT} <= statuses  # failed and pending commits are among the designed turns


def test_ablation_cases_and_a_disabled_capability_fails_them():
    s, _ = load()
    got = C.ablation_cases(s)
    targeted = [c for c in got if c.changed is not None]
    assert len(got) >= 10 and all(c.ok for c in got) and all(c.changed for c in targeted)
    broken = s.model_copy(update={"selfstate": s.selfstate.model_copy(update={"clarify_uncertainty": 2.0})})
    cats = {k: SC.Category(k) for k in SC.CATEGORIES}
    G.deterministic_cases(cats, broken, thresholds())
    ab = SC.settle(cats["ablation"])
    assert ab.status == SC.FAILED and ab.checks[0].component == "selfstate"
    assert "uncertain-after-retrieval-clarifies" in ab.checks[0].detail


def test_junit_parse_maps_tests_to_scenarios_and_statuses(tmp_path):
    x = tmp_path / "j.xml"
    x.write_text("""<testsuites><testsuite>
<testcase classname="tests.capture.test_capture" name="test_false_memory_negatives" time="1.5"/>
<testcase classname="tests.vector.test_vector" name="test_locked_store_reports_degraded" time="2"><failure message="boom"/></testcase>
<testcase classname="tests.mcp.test_live_clients" name="test_claude_records_codex_recalls"><skipped message="no codex"/></testcase>
</testsuite></testsuites>""", encoding="utf-8")
    got = suites._parse(x, "invariants", "suite")
    by = {c.name.split("::")[1]: (cat_, c) for cat_, c in got}
    assert by["test_false_memory_negatives"][1].status == SC.PASSED and "S5" in by["test_false_memory_negatives"][1].scenarios
    assert by["test_locked_store_reports_degraded"][1].status == SC.FAILED
    assert by["test_claude_records_codex_recalls"][1].status == SC.NOT_RUN
    assert all(c == "model_assisted" for c, _ in suites._parse(x, "invariants", "live"))


def _scale(hybrid=0.741, leaks=0, win=0.9, after_cap=30, n_win=30):
    mode = lambda r, nd, lk=0: {"recall@5": r, "ndcg@10": nd, "scope_leaks": lk, "unlabeled_non_facts": 0,  # noqa: E731
                                "failures": [], "degraded": []}
    held = {"split": "heldout", "queries": 58,
            "modes": {"dense": mode(0.690, 0.645), "lexical": mode(0.638, 0.539), "hybrid": mode(hybrid, 0.668, leaks)}}
    window = {"split": "window", "queries": n_win, "after_cap": after_cap,
              "modes": {m: mode(win, 0.8) for m in ("dense", "lexical", "hybrid")}}
    return held, window


def test_retrieval_scale_miss_is_reported_not_failed_until_switched():
    """decisions.md #51/#52: a quality miss at 10,000 memories is `degraded`; a scope leak is always `failed`."""
    t = thresholds()
    ts = t["retrieval_scale"]
    assert ts["corpus_memories"] == 10000 and ts["miss_status"] == SC.DEGRADED
    assert {k: ts[k] for k in t["retrieval"]} == t["retrieval"]  # the SPEC 11.2 values, unchanged
    c = SC.Category("retrieval_scale")
    c.checks = G.scale_checks(*_scale(), ts)
    assert SC.settle(c).status == SC.DEGRADED and SC.verdict({"retrieval_scale": c}, {"retrieval_scale"})[0]
    c.checks = G.scale_checks(*_scale(), {**ts, "miss_status": SC.FAILED})  # what the recall-fix packet switches
    assert SC.settle(c).status == SC.FAILED and not SC.verdict({"retrieval_scale": c}, {"retrieval_scale"})[0]
    c.checks = G.scale_checks(*_scale(hybrid=0.9, leaks=1), ts)
    assert SC.settle(c).status == SC.FAILED  # a leak is a correctness failure, never a reported miss
    c.checks = G.scale_checks(*_scale(hybrid=0.9), ts)
    assert SC.settle(c).status == SC.PASSED
    c.checks = G.scale_checks(*_scale(hybrid=0.9, after_cap=12), ts)  # windows did not exceed the cap: not covered
    assert SC.settle(c).status == SC.DEGRADED
    assert SC.settle(SC.Category("retrieval_scale")).status == SC.NOT_RUN
    assert not SC.verdict({"retrieval_scale": SC.Category("retrieval_scale")}, {"retrieval_scale"})[0]
    assert "retrieval_scale" in G.SCOPES["core"]
