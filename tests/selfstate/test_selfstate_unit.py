"""WP-09 unit: working self, drives, appraisal, attention, scoring, focus door (SPEC 7.1, 7.2, 3.2).

Real pure functions and the real persisted owner with a controlled clock; no mocks.
"""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from humanai.contracts import ActType
from humanai.selfstate import (Candidate, Choice, Item, SelfState, Signal, SignalKind, WorkingSelf, apply, attend,
                               check_policy, decay, measure_load, new_identity, next_act, projection, rank, settle)
from humanai.settings import load

pytestmark = pytest.mark.unit
SRC = Path(__file__).resolve().parents[2] / "src" / "humanai"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    s, layout = load(tmp_path)
    return s, layout


def fresh(s, at=T0) -> WorkingSelf:
    return WorkingSelf(identity=new_identity(s.selfstate.identity, at), updated_at=at)


def sig(kind, eid="ev-1", at=T0, **kw) -> Signal:
    return Signal(kind=kind, evidence_id=eid, at=at, **kw)


# ---------------- identity ----------------

def test_identity_defaults_and_versioned_configuration(env, tmp_path):
    s, layout = env
    st = SelfState(s, layout, Clock())
    ident = st.state.identity
    cur = ident.current
    assert cur.version == 1 and cur.display_name == "HumanAI"
    assert cur.traits == {"warmth": 0.6, "directness": 0.7, "curiosity": 0.6, "diligence": 0.8, "openness": 0.6}
    assert cur.values == ("accuracy", "honesty about uncertainty", "respect for user intent", "usefulness",
                          "continuity")
    # ordinary appraisal events never rewrite identity
    for k in SignalKind:
        st.observe(sig(k, key="x"))
    assert st.state.identity == ident
    # explicit user configuration appends a version; history kept; same UUID
    layout.settings_file.parent.mkdir(parents=True, exist_ok=True)
    layout.settings_file.write_text('[selfstate.identity]\ndisplay_name = "Wren"\n'
                                    'traits = { warmth = 0.7, directness = 0.7, curiosity = 0.6, diligence = 0.8, '
                                    'openness = 0.6 }\n', encoding="utf-8")
    s2, _ = load(tmp_path)
    st2 = SelfState(s2, layout, Clock(T0 + timedelta(hours=1)))
    i2 = st2.state.identity
    assert i2.id == ident.id and i2.created_at == ident.created_at
    assert [v.version for v in i2.versions] == [1, 2] and i2.versions[0] == cur
    assert i2.current.display_name == "Wren" and i2.current.traits["warmth"] == 0.7
    assert "user configuration" in i2.current.reason
    assert st2.state.trace[-1].target == "identity"
    # restarting again with the same configuration adds nothing
    assert SelfState(s2, layout, Clock(T0 + timedelta(hours=2))).state.identity == i2


# ---------------- transitions, bounds, decay, trace ----------------

def test_updates_are_bounded_and_traced_with_evidence(env):
    s, _ = env
    ws = fresh(s)
    for i in range(10):
        ws = apply(ws, sig(SignalKind.conflict, f"conflict-{i}"), s.selfstate)
        ws = apply(ws, sig(SignalKind.failure, f"fail-{i}", key="ImportError"), s.selfstate)
    a, d = ws.appraisal, ws.drives
    assert a.tension == 1.0 and a.uncertainty == 1.0 and a.valence == -1.0
    assert d.competence == 1.0 and d.understanding == 1.0
    assert ws.failures == {"ImportError": 10}
    assert [c.evidence_id for c in ws.trace[-2:]] == ["conflict-9", "fail-9"]
    assert "tension" in ws.trace[0].change and ws.trace[0].target == "state:conflict"
    ws = apply(ws, sig(SignalKind.success, "ok-1", key="ImportError"), s.selfstate)
    assert ws.failures == {} and ws.appraisal.valence > -1.0
    ws = apply(ws, sig(SignalKind.question, "q-1", key="which repo?"), s.selfstate)
    assert ws.open_questions == ("which repo?",)
    ws = apply(ws, sig(SignalKind.resolved, "q-2", key="which repo?"), s.selfstate)
    assert ws.open_questions == ()
    ws = apply(ws, sig(SignalKind.load, "m-1", magnitude=0.8), s.selfstate)
    assert ws.appraisal.load == pytest.approx(0.8)
    with pytest.raises(ValueError):
        Signal(kind=SignalKind.success, evidence_id="", at=T0)  # every update names its trigger


def test_decay_toward_neutral_with_half_life(env):
    s, _ = env
    hl = s.selfstate.half_life_minutes
    assert hl == 30
    ws = apply(fresh(s), sig(SignalKind.failure, key="e"), s.selfstate)
    t, v = ws.appraisal.tension, ws.appraisal.valence
    later = settle(ws, T0 + timedelta(minutes=hl), s.selfstate)
    assert later.appraisal.tension == pytest.approx(t / 2) and later.appraisal.valence == pytest.approx(v / 2)
    assert settle(ws, T0 - timedelta(minutes=5), s.selfstate) == ws  # clock going back never exaggerates
    assert settle(ws, T0 + timedelta(days=2), s.selfstate).appraisal.tension < 1e-9
    assert decay(1.0, 0, 60) == 1.0
    # a new event applies after decaying to its own time
    nxt = apply(ws, sig(SignalKind.failure, at=T0 + timedelta(minutes=hl), key="e"), s.selfstate)
    assert nxt.appraisal.tension == pytest.approx(t / 2 + s.selfstate.events["failure"]["tension"])
    assert ws.failures == {"e": 1} and nxt.failures == {"e": 2}  # counts are evidence, not mood: no decay


def test_restart_neither_resets_nor_exaggerates(env):
    s, layout = env
    clock = Clock()
    a = SelfState(s, layout, clock)
    a.observe(sig(SignalKind.conflict, "c-1"))
    a.request_focus("proj", Choice(focus_target="fix the flaky test", selected=("m1",), deferred=(), budget=100,
                                   salience={}), "user request", "ev-req")
    before = a.state
    assert before.appraisal.tension > 0
    # same instant: identical state after a restart
    b = SelfState(s, layout, Clock(T0))
    assert b.state == before
    # 30 minutes later: exactly one half-life of decay, applied once, from persisted timestamps
    c = SelfState(s, layout, Clock(T0 + timedelta(minutes=30)))
    assert c.state.appraisal.tension == pytest.approx(before.appraisal.tension / 2)
    assert c.state.identity.id == before.identity.id
    assert c.state.attention.focus_target == "fix the flaky test" and c.state.attention.evidence_id == "ev-req"
    d = SelfState(s, layout, Clock(T0 + timedelta(minutes=30)))  # restart again: still one half-life
    assert d.state.appraisal.tension == pytest.approx(before.appraisal.tension / 2)


def test_measured_load():
    assert measure_load(1500, 2000, 1, 10, 0, 0) == pytest.approx(0.75)
    assert measure_load(0, 2000, 9, 10, 0, 0) == pytest.approx(0.9)
    assert measure_load(0, 0, 0, 0, 3, 4) == pytest.approx(0.75)
    assert measure_load(5000, 2000, 0, 0, 0, 0) == 1.0


# ---------------- decisions and ablation ----------------

def test_appraisal_and_drives_change_the_next_act_ablation(env):
    s, _ = env
    p = s.selfstate
    calm = fresh(s)
    unsure = apply(apply(calm, sig(SignalKind.conflict, "c"), p), sig(SignalKind.question, "q", key="which DB?"), p)
    assert unsure.appraisal.uncertainty >= p.clarify_uncertainty
    assert next_act(calm, p, retrieved=False).act == ActType.respond
    assert next_act(unsure, p, retrieved=False).act == ActType.retrieve_context
    d = next_act(unsure, p, retrieved=True)
    assert d.act == ActType.clarify and d.contributions["uncertainty"] >= p.clarify_uncertainty
    assert next_act(unsure, p, retrieved=True, on=False).act == ActType.respond  # ablation removes the effect
    failing = calm
    for i in range(p.repeat_failure_count):
        failing = apply(failing, sig(SignalKind.failure, f"f{i}", key="pytest:ImportError"), p)
    d = next_act(failing, p, retrieved=True, error_type="pytest:ImportError")
    assert d.act == ActType.plan_goal and "revise the plan" in d.reason
    assert next_act(failing, p, retrieved=True, error_type="pytest:ImportError", on=False).act == ActType.respond
    loaded = apply(calm, sig(SignalKind.load, "m", magnitude=0.9), p)
    assert next_act(loaded, p, retrieved=True, background=True).act == ActType.defer
    assert next_act(loaded, p, retrieved=True, background=False).act == ActType.respond  # foreground still served


def test_drive_pressure_changes_a_background_choice(env):
    s, _ = env
    p = s.selfstate
    investigate = Candidate(id="investigate", description="resolve the conflicting deploy-target assertions",
                            expected_benefit=0.5, cost=0.2, goal_alignment=0.5, urgency=0.2, drive="understanding")
    tidy = Candidate(id="tidy", description="compact old episode summaries", expected_benefit=0.55, cost=0.2,
                     goal_alignment=0.5, urgency=0.2, drive="coherence")
    curious = apply(fresh(s), sig(SignalKind.conflict, "c"), p)
    assert [x.candidate_id for x in rank([tidy, investigate], curious, p)][0] == "investigate"
    assert [x.candidate_id for x in rank([tidy, investigate], curious, p, drives_on=False)][0] == "tidy"


def test_due_commitment_and_request_outrank_unrelated_curiosity(env):
    s, _ = env
    p = s.selfstate
    ws = fresh(s)
    for i in range(10):
        ws = apply(ws, sig(SignalKind.novelty, f"n{i}"), p)
        ws = apply(ws, sig(SignalKind.question, f"q{i}"), p)
    assert ws.drives.understanding == 1.0  # maximum curiosity pressure
    curiosity = Candidate(id="curiosity", description="explore an interesting unrelated library", expected_benefit=1.0,
                          cost=0.0, goal_alignment=1.0, urgency=1.0, drive="understanding", relevance=1.0)
    request = Candidate(id="request", description="answer the user's question", expected_benefit=0.2, cost=0.8,
                        active_request=True, drive="connection")
    due = Candidate(id="due", description="send the promised status summary", expected_benefit=0.2, cost=0.8,
                    due_commitment=True)
    ranked = rank([curiosity, request, due], ws, p)
    assert [x.candidate_id for x in ranked][:2] == ["request", "due"] and ranked[2].candidate_id == "curiosity"
    c = ranked[2].contributions
    assert set(c) == {"benefit", "cost", "alignment", "urgency", "drive", "priority_tier"}
    assert c["drive"] == p.score["drive"] * 1.0 and ranked[2].policy_version == p.policy_version
    # gates come first: unauthorized / over budget / unready / irrelevant interruption never win
    gated = [Candidate(id="a", description="x", expected_benefit=1, authorized=False, active_request=True),
             Candidate(id="b", description="x", expected_benefit=1, within_budget=False),
             Candidate(id="c", description="x", expected_benefit=1, dependencies_ready=False),
             Candidate(id="d", description="x", expected_benefit=1, evidence_ok=False),
             Candidate(id="e", description="novel", expected_benefit=1, relevance=0.1, interrupts_user=True),
             Candidate(id="f", description="novel", expected_benefit=1, relevance=0.1, starts_project=True)]
    out = rank(gated + [request], ws, p)
    assert out[0].candidate_id == "request"
    assert all(not x.eligible and x.gate for x in out[1:])
    assert "novelty without relevance" in {x.candidate_id: x.gate for x in out}["e"]


def test_policy_refuses_a_tier_that_could_lose(env):
    s, _ = env
    check_policy(s.selfstate)
    with pytest.raises(ValueError, match="priority_tier_bonus"):
        check_policy(s.selfstate.model_copy(update={"priority_tier_bonus": 3.5}))
    with pytest.raises(ValueError, match="unknown fields"):
        check_policy(s.selfstate.model_copy(update={"events": {"failure": {"mood": 1.0}}}))


# ---------------- attention ----------------

def items():
    return [Item(id="req", tokens=200, relevance=1.0, active_request=True),
            Item(id="trivia1", tokens=400, relevance=0.5, novelty=1.0),
            Item(id="trivia2", tokens=400, relevance=0.45),
            Item(id="novel-irrelevant", tokens=100, relevance=0.05, novelty=1.0),
            Item(id="stale", tokens=50, relevance=0.9, valid=False),
            Item(id="due", tokens=150, relevance=0.2, due_commitment=True),
            Item(id="conflict", tokens=150, relevance=0.4, conflict=True)]


def test_attention_changes_selected_context_ablation(env):
    s, _ = env
    ws = fresh(s)
    on = attend(items(), ws, 1000, s.selfstate)
    off = attend(items(), ws, 1000, s.selfstate, on=False)
    assert off.selected == ("req", "trivia1", "trivia2")  # retrieval order until the budget is spent
    assert dict(off.deferred)["due"] == "over budget"
    assert on.selected[0] == "req" and on.focus_target == "req"
    assert {"due", "conflict"} <= set(on.selected) and "stale" not in on.selected
    assert on.selected != off.selected
    why = dict(on.deferred)
    assert why["stale"].startswith("invalid") and why["novel-irrelevant"].startswith("low salience")
    # under load the working set tightens but keeps the active request
    loaded = apply(ws, sig(SignalKind.load, "m", magnitude=1.0), s.selfstate)
    tight = attend(items(), loaded, 1000, s.selfstate)
    assert tight.budget == 500 and tight.selected[0] == "req" and len(tight.selected) < len(on.selected)
    assert any("over budget" in r for _, r in tight.deferred)
    huge = [Item(id="req", tokens=5000, relevance=1.0, active_request=True)]
    assert attend(huge, loaded, 1000, s.selfstate).selected == ("req",)


def test_projection_is_short_and_scope_aware(env):
    s, layout = env
    st = SelfState(s, layout, Clock())
    st.request_focus("project-a", Choice(focus_target="migrate the Orion build", selected=("m1",), deferred=(),
                                         budget=100, salience={}), "user request", "ev-1")
    ws = st.state
    a = projection(ws, {"project-a", "user"})
    b = projection(ws, {"project-b", "user"})
    assert "HumanAI" in a and str(ws.identity.id) in a and "migrate the Orion build" in a and "uncertainty" in a
    assert "Orion" not in b and str(ws.identity.id) in b  # another project's focus never leaks
    assert len(a) < 400


# ---------------- the focus-change door ----------------

DOOR_FIELDS = {"attention", "focus_target", "working_set", "_ws"}


def door_offenders(root: Path) -> list[str]:
    """Focus/working-set changes outside `humanai.selfstate`: building Attention, assigning or passing its fields."""
    out = []
    for f in sorted(root.rglob("*.py")):
        if f.relative_to(root).parts[0] == "selfstate":
            continue
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"), str(f))):
            where = f"{f.relative_to(root)}:{getattr(n, 'lineno', 0)}"
            if isinstance(n, ast.Call):
                fn = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                if fn == "Attention":
                    out.append(f"{where} builds Attention")
                out += [f"{where} passes {k.arg}=" for k in n.keywords if k.arg in DOOR_FIELDS]
            elif isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del)) and n.attr in DOOR_FIELDS:
                out.append(f"{where} assigns .{n.attr}")
            elif isinstance(n, ast.Dict):
                out += [f"{where} dict key {k.value!r}" for k in n.keys
                        if isinstance(k, ast.Constant) and k.value in DOOR_FIELDS]
    return sorted(out, key=lambda x: (x.split(":")[0], int(x.split(":")[1].split()[0])))


def test_focus_changes_only_through_the_door():
    assert door_offenders(SRC) == []


def test_door_guard_catches_a_bypass(tmp_path):
    (tmp_path / "selfstate").mkdir()
    (tmp_path / "selfstate" / "ok.py").write_text("ws.attention = Attention(focus_target='x')\n", encoding="utf-8")
    (tmp_path / "cognition").mkdir()
    (tmp_path / "cognition" / "bad.py").write_text(
        "d.selfstate.request_focus('ns', choice, 'why', 'ev')\n"  # the door: fine
        "ws = ws.model_copy(update={'attention': a})\n"
        "d.selfstate._ws = other\n"
        "x = Attention(namespace='n')\n"
        "ws.attention.working_set = ()\n", encoding="utf-8")
    bad = str(Path("cognition") / "bad.py")
    assert door_offenders(tmp_path) == [f"{bad}:2 dict key 'attention'", f"{bad}:3 assigns ._ws",
                                        f"{bad}:4 builds Attention", f"{bad}:5 assigns .working_set"]
