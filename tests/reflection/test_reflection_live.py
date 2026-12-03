"""WP-16 live: idle reflection and dream with the installed, authenticated native `claude` as the reasoner
(a few cents). Real Neo4j, ledger, learning store, controller, scheduler, local tool executor; nothing scripted.

    uv run pytest tests/reflection -q -m live
"""
import time

import pytest

from conftest import PY, idle_cycle, make_stack, run_tool
from humanai.capture import Statement, is_fact_about_user
from humanai.cognition import receipt, stimulus
from humanai.contracts import (ActStatus, AttributionMode, EpistemicStatus, Lifecycle, MemoryKind, ReceiptKind, Scope,
                               SourceActor, StimulusKind, TaskState)
from humanai.providers.base import Store
from humanai.providers.claude import ClaudeAdapter, diagnose
from humanai.retrieval import attribution_note
from humanai.settings import load

pytestmark = pytest.mark.live
MISSING = "import humanai_reflect_missing_dep"
MODEL_ON = {"egress": {"autonomous_model_calls": True}, "providers": {"enabled": ["claude"]}}


@pytest.fixture(scope="module", autouse=True)
def ready():
    dg = diagnose(load()[0])
    if not dg.available:
        pytest.skip(f"claude unavailable: {dg.detail} ({dg.action})")


def claude(s, layout):
    return ClaudeAdapter(s, layout, Store(layout.ledger))


def task_egress(st, tid):
    return [e for e in st.led.egress_log(500) if e["task_id"] == tid]


# ---------------- scenario 7 / SPEC 8.1 example 3 ----------------

def test_idle_reflection_on_repeated_failures_records_a_grounded_hypothesis_within_budget(root, work, tmp_path):
    with make_stack(root, tmp_path, reasoner_from=claude, **MODEL_ON) as st:
        runs = [run_tool(st, work, [PY, "-c", MISSING]) for _ in range(3)]  # same error, independent tasks
        assert [t["state"] for t, _ in runs] == ["failed"] * 3
        rids = {r.receipt.id for _, r in runs}
        episodes = {t["episode_id"] for t, _ in runs}

        t0 = time.monotonic()
        out = idle_cycle(st)
        took = time.monotonic() - t0
        assert out["started"], (out, st.refl.last)
        t = st.led.get(out["started"])
        assert t["origin"] == "background" and t["payload"]["requires_model"], t
        assert t["state"] == TaskState.succeeded.value, (t["summary"], st.led.acts(t["id"]))
        assert took < st.s.budget.cycle_seconds  # within the background wall clock

        [act] = st.led.acts(t["id"])  # the trace: input evidence, operation, result, changes, next step
        res = act["result"]
        assert act["critic"]["passed"] and res.status == ActStatus.succeeded and res.operation.startswith("hypothesis")
        assert res.state_changes[0].target == "evidence" and res.state_changes[-1].target == "hypothesis"
        assert res.detail.startswith("next: ") and "hypothesis, unvalidated" in res.uncertainty
        cited = set(res.evidence_ids) & rids
        assert len(cited) >= st.s.reflection.min_cited
        sent = task_egress(st, t["id"])
        assert sent and all(e["origin"] == "background" and e["outcome"] == "sent" for e in sent)
        assert sent[-1]["purpose"] == "reflect_issue" and len(sent) <= st.s.budget.max_model_calls
        assert sum(e["tokens"] for e in sent) <= st.s.budget.cycle_tokens  # reserved within the cycle cap
        assert 0 < res.observed_cost.tokens <= st.s.budget.cycle_tokens and res.observed_cost.seconds > 0

        rec = st.cap.store.get_memory(st.ns, [Scope.project], res.receipt.ref)
        assert rec.epistemic_status == EpistemicStatus.hypothetical and rec.lifecycle == Lifecycle.candidate
        assert rec.attribution.mode == AttributionMode.hypothetical and rec.kind == MemoryKind.semantic
        assert {"reflection", "hypothesis", "validation:unvalidated"} <= set(rec.tags)
        assert all(r in rec.provenance.evidence_excerpt for r in cited)
        assert {str(x) for x in rec.provenance.source_memory_ids} == episodes
        assert "Proposed check:" in rec.content and "Next step:" in rec.content
        assert "humanai_reflect_missing_dep" in rec.content or "module" in rec.content.lower()  # grounded output
        assert not is_fact_about_user(rec) and attribution_note(rec) == "hypothetical, not an observed fact"
        print(f"\nEVIDENCE S7 task {t['id']} {took:.1f}s egress {[(e['purpose'], e['tokens']) for e in sent]} "
              f"hypothesis {rec.id}: {rec.content}")


# ---------------- scenario 5 / SPEC 8.1 example 5 ----------------

def outcome(st, content):
    """An externally finished measurement (the `outcome_record` path): receipt + publication -> lived episode."""
    rc = receipt(ReceiptKind.tool_run, "bench", 0, "0" * 64)
    t, _ = st.led.record_outcome(st.ns, stimulus(StimulusKind.tool_result, st.ns, Scope.project, content),
                                 TaskState.succeeded, content, rc,
                                 {"namespace": st.ns, "scope": "project", "content": content, "source_actor": "tool",
                                  "receipt_id": rc.id}, f"{st.ns}:bench:{content}")
    return st.ctl.publish(st.led.get(t["id"]))["episode_id"]


def test_a_dream_stays_a_labeled_hypothesis_until_a_later_benchmark_supports_it(root, work, tmp_path):
    with make_stack(root, tmp_path, reasoner_from=claude, **MODEL_ON) as st:
        seen = [outcome(st, f"Retrieval benchmark {k}: p95 latency {ms} ms over 200 queries; the query embedding is "
                        "recomputed for every repeated query") for k, ms in enumerate((840, 910, 870))]
        out = idle_cycle(st)
        assert out["started"], (out, st.refl.last)
        t = st.led.get(out["started"])
        assert t["payload"]["idle_unit"] == "dream" and t["state"] == TaskState.succeeded.value, t["summary"]
        [act] = st.led.acts(t["id"])
        assert act["critic"]["passed"] and task_egress(st, t["id"])[-1]["purpose"] == "dream"
        dream = st.cap.store.get_memory(st.ns, [Scope.project], act["result"].receipt.ref)
        assert dream.epistemic_status == EpistemicStatus.hypothetical and dream.lifecycle == Lifecycle.candidate
        assert dream.kind not in (MemoryKind.episodic, MemoryKind.autobiographical)  # never a lived episode
        assert {"dream", "hypothesis"} <= set(dream.tags) and not is_fact_about_user(dream)
        assert attribution_note(dream) == "hypothetical, not an observed fact"
        assert {str(x) for x in dream.provenance.source_memory_ids} <= set(seen) and dream.provenance.source_memory_ids
        assert not st.learn._q("SELECT * FROM chapter_queue WHERE episode_id=?", str(dream.id))  # not autobiography
        print(f"\nEVIDENCE S5 dream {dream.id} ({dream.kind.value}, {dream.epistemic_status.value}, "
              f"{dream.lifecycle.value}): {dream.content}")

        # repeated reflection is not validation
        echo = st.cap.remember(st.ns, Statement(
            content=f"Reflecting again: {dream.content}", scope=Scope.project, occurred_at=dream.recorded_time,
            kind=MemoryKind.self_model, source_actor=SourceActor.assistant, tags=["reflection"],
            sources=[str(dream.id)]), f"{st.ns}:echo")
        no = st.refl.support(st.ns, [Scope.project], str(dream.id), echo.memory_id)
        assert not no["supported"] and "not a tool-verified" in no["why"]
        old = st.refl.support(st.ns, [Scope.project], str(dream.id), seen[0])
        assert not old["supported"] and "predates" in old["why"]
        # a later real controlled run can
        bt, br = run_tool(st, work, [PY, "-c", "import time; t=time.perf_counter(); sum(range(10**6)); "
                                     "print(f'cached p95 {(time.perf_counter()-t)*1000:.1f} ms')"])
        assert br.status == ActStatus.succeeded and bt["episode_id"]
        yes = st.refl.support(st.ns, [Scope.project], str(dream.id), bt["episode_id"])
        assert yes["supported"], yes
        cur = st.cap.store.get_memory(st.ns, [Scope.project], yes["memory_id"])
        assert "validation:supported" in cur.tags and cur.epistemic_status == EpistemicStatus.hypothetical
        assert bt["episode_id"] in {str(x) for x in cur.provenance.source_memory_ids}


# ---------------- scenario 16 ----------------

def test_an_exhausted_background_budget_stops_reflection_and_the_foreground_is_served(root, work, tmp_path):
    with make_stack(root, tmp_path, reasoner_from=claude, budget={"daily_background_tokens": 50}, **MODEL_ON) as st:
        for _ in range(3):
            run_tool(st, work, [PY, "-c", MISSING])
        out = idle_cycle(st)
        t = st.led.get(out["started"])
        assert t["state"] == TaskState.failed.value and "budget exceeded" in t["summary"], t["summary"]
        [e] = task_egress(st, t["id"])
        assert e["outcome"].startswith("refused: budget exceeded: background tokens today")  # nothing was sent
        [act] = st.led.acts(t["id"])
        assert act["critic"]["failure_category"] == "budget_exceeded"
        assert not [c for c in act["result"].state_changes if c.target == "hypothesis"]  # no hypothesis written
        ft, fr = run_tool(st, work, [PY, "-c", "print('foreground ok')"])  # the foreground is not starved
        assert ft["state"] == "succeeded" and fr.receipt.exit_status == 0
