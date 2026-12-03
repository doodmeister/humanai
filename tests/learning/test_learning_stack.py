"""WP-15 integration on an isolated native install: real Neo4j (procedures, episodes, chapters through the capture
door), real SQLite ledger and learning store, real controller + local tool executor running real `python -m pytest`
in a synthetic project. No mocks. Run from PowerShell."""
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from humanai.capture import CaptureService, Statement
from humanai.cognition import Controller, stimulus
from humanai.contracts import ActStatus, EpistemicStatus, Lifecycle, MemoryKind, Scope, SourceActor, StimulusKind
from humanai.graph import GraphStore
from humanai.learning import Learning
from humanai.ledger import Ledger
from humanai.selfstate import SelfState
from humanai.settings import Layout, load

pytestmark = pytest.mark.integration
PY = sys.executable
PYTEST = [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
TEST = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"


@pytest.fixture
def stack(root, tmp_path):
    s, layout = load(root)
    with GraphStore.open(s, layout) as g:
        cap = CaptureService(s, g)
        led = Ledger(tmp_path / "ops.sqlite3")
        own = Layout(tmp_path)
        me = SelfState(s, own)
        learn = Learning(s, own, cap, ledger=led, selfstate=me)
        ctl = Controller(s, layout, led, capture=cap)
        ctl.learning = learn
        yield SimpleNamespace(s=s, g=g, cap=cap, led=led, ctl=ctl, learn=learn, me=me,
                              ns=f"learn-{uuid.uuid4().hex[:8]}")
        learn.close()
        led.close()


def project(d: Path, marker: bool = True) -> Path:
    (d / "tests" / "unit").mkdir(parents=True)
    if marker:
        (d / "pyproject.toml").write_text("[project]\nname = 'calc'\nversion = '0'\n", encoding="utf-8")
    (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (d / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    (d / "tests" / "unit" / "test_more.py").write_text(TEST.replace("test_add", "test_more"), encoding="utf-8")
    return d


def run(st, work: Path, cwd: Path, argv=PYTEST, ns=None, **payload):
    """One authorized task through the real controller; returns (state, last act result, ran in cwd)."""
    ns = ns or st.ns
    step = {"act": "execute_authorized_task", "argv": list(argv), "cwd": str(cwd),
            "grant": {"roots": [str(work)], "allowlist": [PY]}}
    t, _ = st.led.submit(ns, "foreground", stimulus(StimulusKind.authorized_task, ns, Scope.project, "run tests"),
                         {"steps": [step], "scopes": ["project"], **payload}, idempotent=False, max_attempts=1)
    t = st.led.lease(t["id"], "o", 300)
    state = st.ctl.run(t, "o")
    res = st.led.acts(t["id"])[-1]["result"]
    return SimpleNamespace(state=state.value, res=res, task=t["id"],
                           changes=[c.change for c in res.state_changes], ok=res.status == ActStatus.succeeded)


def proc(st, ns=None):
    return st.learn.procedure(ns or st.ns, "project", "python-tests")


# ---------------- scenario 9 / SPEC 8.1 example 2 ----------------

def test_run_tests_from_the_project_root_is_learned_validated_and_scoped(stack, work):
    st = stack
    d = work / st.ns
    p = project(d / "proj")

    first = run(st, work, p / "tests")  # an authorized test run with the wrong working directory
    assert (first.state, first.res.receipt.exit_status) == ("failed", 2), first.res
    assert proc(st) is None
    fixed = run(st, work, p)  # the same command from the project root
    assert fixed.ok, fixed.res
    learned = proc(st)
    assert learned and learned["state"] == "candidate" and learned["rule"] == "cwd_to_root"
    assert sorted(learned["source_tasks"]) == sorted([first.task, fixed.task])
    [ep_id] = learned["episodes"]
    ep = st.cap.store.get_memory(st.ns, [Scope.project], ep_id)  # one episode: the error and the corrected run
    assert ep.kind == MemoryKind.episodic and ep.epistemic_status == EpistemicStatus.tool_verified
    assert first.res.receipt.id in ep.provenance.evidence_excerpt and fixed.res.receipt.id in ep.provenance.evidence_excerpt
    assert "failed (exit 2" in ep.content and "succeeded (exit 0)" in ep.content
    rec = st.cap.store.get_memory(st.ns, [Scope.project], learned["memory_id"])
    assert rec.kind == MemoryKind.procedural and "state:candidate" in rec.tags
    assert [str(x) for x in rec.provenance.source_memory_ids] == [ep_id]
    assert "precondition:project_root_marker" in rec.tags and rec.scope == Scope.project and rec.namespace == st.ns

    # memory-only baseline vs learned procedure on the same matching case (another subdirectory, a later task)
    base = run(st, work, p / "tests" / "unit", procedures=False)
    assert base.state == "failed" and not any("applied" in c for c in base.changes)
    used = run(st, work, p / "tests" / "unit")
    assert used.ok, used.res
    assert any(c.startswith("applied candidate procedure") for c in used.changes), used.changes
    assert used.res.uncertainty and "candidate" in used.res.uncertainty  # uncertainty visible while unvalidated
    assert st.learn.procedure(st.ns, "project", "python-tests")["applications"][-1]["cwd_to"] == str(p)
    assert proc(st)["state"] == "validated" and used.task not in proc(st)["source_tasks"]
    assert sum(1 for x in (used,) if x.ok) >= sum(1 for x in (base,) if x.ok)  # learned >= memory-only baseline

    again = run(st, work, p / "tests")  # a second independent task
    assert again.ok and proc(st)["state"] == "active"
    cur = st.cap.store.get_memory(st.ns, [Scope.project], proc(st)["memory_id"])
    hist = st.cap.history(st.ns, [Scope.project], str(cur.id))
    assert [st.learn.state_of(r) for r in hist] == ["candidate", "validated", "active"]
    assert [r.lifecycle for r in hist] == [Lifecycle.superseded, Lifecycle.superseded, Lifecycle.active]
    assert ep_id in {str(x) for x in cur.provenance.source_memory_ids}  # still derived from the episode
    apps = [a for a in proc(st)["applications"] if a["decision"] == "applied"]
    assert [a["outcome"] for a in apps] == ["success", "success"]  # whether it helped is recorded

    # incompatible contexts never apply it: another project's namespace, a directory without a root marker
    other = f"{st.ns}-other"
    q = project(work / other / "proj")
    elsewhere = run(st, work, q / "tests" / "unit", ns=other)
    assert elsewhere.state == "failed" and not any("procedure" in c for c in elsewhere.changes)
    assert proc(st, other) is None
    loose = project(d / "loose", marker=False)
    refused = run(st, work, loose / "tests")
    assert refused.state == "failed", refused.res
    assert any("precondition not met" in c for c in refused.changes), refused.changes
    assert [a["decision"] for a in proc(st)["applications"]][-1] == "refused"


def test_a_changed_command_is_never_learned_as_a_repair(stack, work):
    st = stack
    p = project(work / st.ns / "proj")
    assert run(st, work, p / "tests").state == "failed"
    # "repair" by deselecting the failing test (and moving to the root): the argument list changed
    bypass = run(st, work, p, argv=PYTEST + ["--deselect", "tests/test_calc.py::test_add"])
    assert bypass.ok
    assert any("not learned: the argument list changed" in c for c in bypass.changes), bypass.changes
    assert proc(st) is None


# ---------------- scenario 23 ----------------

def test_chapter_capability_pattern_and_staleness_and_no_trait_from_a_scoped_procedure(stack, work):
    st = stack
    d = work / st.ns
    d.mkdir(parents=True)
    ok = [PY, "-c", "print('ok')"]
    bad = [PY, "-c", "import sys; sys.exit('ERROR: flaky fixture missing')"]
    runs = [run(st, work, d, argv=a) for a in (bad, bad, ok, bad, ok)]  # five significant, published episodes
    assert [r.state for r in runs] == ["failed", "failed", "succeeded", "failed", "succeeded"]

    # capability estimate per provider/tool/family from verified outcomes, with evidence references
    key = "local/python/python"
    est = st.learn.estimates()[key]
    assert (est.successes, est.failures, est.n) == (2, 3, 5) and runs[-1].res.receipt.id in est.evidence
    assert any(key in c and "change strategy" in c for c in runs[1].changes), runs[1].changes  # repeated failure
    assert not any(x.startswith(key) for x in st.me.state.limits)  # cleared by the later success
    denied = run(st, work, d, argv=["git", "status"])  # tooling not granted: unavailable, not a reasoning failure
    assert denied.state == "failed"
    g = st.learn.estimates()["local/git/git"]
    assert (g.n, g.unavailable) == (0, 1) and g.label().startswith("unknown")
    assert any("Missing prerequisite" in q for q in st.me.state.open_questions)

    # three independent failing tasks of the same command in the same place: a recurring-pattern hypothesis
    pat = st.learn._q("SELECT * FROM patterns WHERE namespace=?", st.ns)
    assert len(pat) == 1 and pat[0]["support"] == 3 and pat[0]["counter"] == 0
    prec = st.cap.store.get_memory(st.ns, [Scope.project], pat[0]["memory_id"])
    assert prec.epistemic_status == EpistemicStatus.inferred and "hypothesis" in prec.tags
    assert "not an established cause" in prec.content

    # the chapter: built once five episodes were published, grounded in them
    [ch] = st.learn._q("SELECT * FROM chapters WHERE namespace=?", st.ns)
    eps = [st.led.get(r.task)["episode_id"] for r in runs]
    chap = st.cap.store.get_memory(st.ns, [Scope.project], ch["memory_id"])
    assert chap.kind == MemoryKind.autobiographical and chap.lifecycle == Lifecycle.active
    assert sorted(str(x) for x in chap.provenance.source_memory_ids) == sorted(eps)
    assert "Verified outcomes: 2 succeeded, 3 failed" in chap.content and all(e in chap.content for e in eps)
    assert "Unresolved" not in chap.content  # the family later succeeded
    assert "not an independent source of facts" in chap.content

    # deleting a source invalidates the chapter (out of normal recall); a rebuild cites only what remains
    st.cap.delete(st.ns, eps[0], f"del-{uuid.uuid4()}")
    chap = st.cap.store.get_memory(st.ns, [Scope.project], ch["memory_id"])
    assert chap.lifecycle == Lifecycle.candidate and "stale" in chap.tags
    assert st.cap.current(st.ns, Scope.project, "chapter:" + ch["title"], "narrative") == []
    [msg] = st.learn.rebuild_stale_chapters(st.ns, "project")
    new_id = msg.rsplit(" ", 1)[1]
    new = st.cap.store.get_memory(st.ns, [Scope.project], new_id)
    srcs = {str(x) for x in new.provenance.source_memory_ids}
    assert new.lifecycle == Lifecycle.active and eps[0] not in srcs and set(eps[1:]) <= srcs
    assert eps[0] not in new.content and "from 4 episodes" in new.content

    # correcting a source also invalidates it; the rebuild cites the corrected version (an explicit milestone chapter
    # over a user-reported episode: a tool-verified outcome cannot be overwritten by a weaker correction)
    told = st.cap.remember(st.ns, Statement(content="Milestone: calc 0.1 released to the team on Monday.",
                                            scope=Scope.project, occurred_at=chap.event_time, kind=MemoryKind.episodic,
                                            importance=0.8), f"ms-{uuid.uuid4()}").memory_id
    ms = st.learn.build_chapter(st.ns, "project", "calc 0.1", [told, eps[2], eps[3]])
    assert ms.committed and told in st.cap.store.get_memory(st.ns, [Scope.project], ms.memory_id).content
    old = st.cap.store.get_memory(st.ns, [Scope.project], told)
    fix = st.cap.correct(st.ns, [Scope.project], told, "Milestone: calc 0.1 released to the team on Tuesday.",
                         old.record_version, f"fix-{uuid.uuid4()}")
    assert fix.committed and fix.superseded == [told]
    stale = st.cap.store.get_memory(st.ns, [Scope.project], ms.memory_id)
    assert stale.lifecycle == Lifecycle.candidate and "stale" in stale.tags
    assert "stale" not in st.cap.store.get_memory(st.ns, [Scope.project], new_id).tags  # not derived from it
    [msg] = st.learn.rebuild_stale_chapters(st.ns, "project")
    again = st.cap.store.get_memory(st.ns, [Scope.project], msg.rsplit(" ", 1)[1])
    assert fix.memory_id in {str(x) for x in again.provenance.source_memory_ids} and "Tuesday" in again.content
    assert told not in again.content

    # a scoped procedure plus repeated self-summaries cannot become a global trait
    p = project(d / "proj")
    run(st, work, p / "tests")
    run(st, work, p)
    pid = proc(st)["memory_id"]
    summaries = [st.cap.remember(st.ns, Statement(
        content="I am methodical: I always run tests from the project root.", scope=Scope.project,
        occurred_at=st.cap.store.get_memory(st.ns, [Scope.project], pid).event_time, kind=MemoryKind.self_model,
        source_actor=SourceActor.assistant, sources=[pid]), f"self-{i}-{uuid.uuid4()}").memory_id for i in range(10)]
    before = st.me.state.identity.current
    out = st.learn.propose_trait("methodical", 0.9, {st.ns: [pid, *summaries, str(again.id)]})
    assert out["status"] == "rejected" and "cannot become a global trait" in out["detail"]
    assert st.me.state.identity.current == before  # no identity version was appended
    gate = st.learn.propose_policy({"min_apply_estimate": 0.9}, dry_run=True)
    assert not gate["adopted"] and st.learn.policy()[0] == 1  # dry run / too little held-out evidence: unchanged


def test_a_delegated_run_to_a_missing_provider_is_unavailable_not_a_failure(stack, work):
    st = stack
    step = {"act": "execute_authorized_task", "provider": "claude", "prompt": "write calc.py", "cwd": str(work),
            "grant": {"roots": [str(work)], "tools": ["Read"]}, "family": "python-edit"}
    t, _ = st.led.submit(st.ns, "foreground", stimulus(StimulusKind.authorized_task, st.ns, Scope.project, "delegate"),
                         {"steps": [step], "scopes": ["project"]}, idempotent=False, max_attempts=1)
    assert st.ctl.run(st.led.lease(t["id"], "o", 300), "o").value == "failed"  # no adapter attached here
    e = st.learn.estimates()["claude/delegate/python-edit"]
    assert (e.n, e.unavailable) == (0, 1) and e.label().startswith("unknown")
