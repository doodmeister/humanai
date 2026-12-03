"""WP-16 integration on an isolated native install, no model: real Neo4j (records through the capture door), real
SQLite ledger and learning store, real controller + scheduler + local tool executor running real failing commands.
No mocks. Run from PowerShell."""
import pytest

from conftest import PY, idle_cycle, make_stack, run_tool
from humanai.capture import is_fact_about_user
from humanai.contracts import ActStatus, MemoryKind, Scope, TaskState

pytestmark = pytest.mark.integration
ERRORS = ["raise ValueError('bad input')", "1/0", "import humanai_no_such_module_q"]


def test_insufficient_evidence_preserves_the_question_without_a_model(root, work, tmp_path):
    with make_stack(root, tmp_path) as st:
        runs = [run_tool(st, work, [PY, "-c", code]) for code in ERRORS]  # three independent failing tasks
        assert [t["state"] for t, _ in runs] == ["failed"] * 3
        rids = [r.receipt.id for _, r in runs]
        episodes = [t["episode_id"] for t, _ in runs]
        assert all(episodes)  # each outcome was published as an episode

        out = idle_cycle(st)
        assert out["started"], out
        t = st.led.get(out["started"])
        assert t["origin"] == "background" and t["state"] == TaskState.succeeded.value, t
        assert t["payload"]["idle_unit"] == "issue" and not t["payload"]["requires_model"]
        [act] = st.led.acts(t["id"])
        res = act["result"]
        assert res.status == ActStatus.succeeded and res.operation.startswith("question preserved")
        assert "insufficient evidence" in res.uncertainty and "share no error" in res.uncertainty
        assert set(rids) <= set(res.evidence_ids) and act["critic"]["passed"]
        assert [c.target for c in res.state_changes] == ["evidence", "open_question"]
        assert not [e for e in st.led.egress_log(500) if e["task_id"] == t["id"]]  # no model call at all
        assert res.observed_cost.tokens == 0

        rec = st.cap.store.get_memory(st.ns, [Scope.project], res.receipt.ref)
        assert rec.kind == MemoryKind.self_model and {"question", "insufficient_evidence"} <= set(rec.tags)
        assert "Open question:" in rec.content and not is_fact_about_user(rec)
        assert all(r in rec.provenance.evidence_excerpt for r in rids)
        assert sorted(str(x) for x in rec.provenance.source_memory_ids) == sorted(episodes)
        assert any("different errors" in q for q in st.me.state.open_questions)  # kept for the user

        again = idle_cycle(st)  # the same evidence is not reflected on twice
        assert again["started"] is None and "already reflected" in st.refl.last["why"], (again, st.refl.last)


def test_an_issue_that_needs_a_model_waits_for_an_enabled_provider(root, work, tmp_path):
    with make_stack(root, tmp_path) as st:
        for _ in range(3):
            t, _ = run_tool(st, work, [PY, "-c", ERRORS[2]])
            assert t["state"] == "failed"
        out = idle_cycle(st)
        assert out["started"] is None and "needs a model" in st.refl.last["why"], (out, st.refl.last)
        assert st.led.queued("background") == []  # nothing parked that could hold the stack up
