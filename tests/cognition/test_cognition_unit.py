"""WP-10 unit: budget, egress door, claim check, repair, critic, defer, ledger reconciliation (SPEC 7.3, 7.5, 3.2).

Real SQLite ledger (temp file), real controller; the only stand-in is a scripted reasoner (labeled unit suite).
"""
import json
import time
import uuid
from datetime import datetime, timezone

import pytest
from pydantic import BaseModel, ValidationError

from humanai.cognition import Controller, Turn, check_claims, critic, parse_with_repair, receipt, stimulus
from humanai.cognition.egress import Budget, BudgetExceeded, EgressRefused, Reply, send
from humanai.contracts import (ActResult, ActStatus, ActType, CognitiveProposal, ContextGetOut, Cost, FailureCategory,
                               ReceiptKind, Scope, Stimulus, StimulusKind, TaskState, Usage)
from humanai.ledger import Ledger
from humanai.settings import load

pytestmark = pytest.mark.unit
OWNER = "test-owner"


class Scripted:
    """Scripted reasoner (unit suite only): returns queued replies, counts transmits."""
    provider, model = "scripted", "scripted-1"

    def __init__(self, *replies, usage=(100, 50)):
        self.replies, self.prompts, self.usage = list(replies), [], usage

    def transmit(self, prompt, *, max_tokens, schema=None):
        self.prompts.append(prompt)
        text = self.replies.pop(0) if self.replies else "ok"
        return Reply(text, Usage(input_tokens=self.usage[0], output_tokens=self.usage[1]) if self.usage else None)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    s, layout = load(tmp_path)
    return s, layout, Ledger(tmp_path / "ops.sqlite3")


def with_(s, section, **kw):
    return s.model_copy(update={section: getattr(s, section).model_copy(update=kw)})


def task(led, steps=None, origin="foreground", idempotent=True, max_attempts=3, content="please help"):
    t, _ = led.submit("ns", origin, stimulus(StimulusKind.user_turn, "ns", Scope.project, content),
                      {"steps": steps or [], "scopes": ["project"]}, idempotent=idempotent, max_attempts=max_attempts)
    return led.lease(t["id"], OWNER, 300)


def prop(act=ActType.respond):
    return CognitiveProposal(id=uuid.uuid4(), act=act, scope=Scope.project, reason="r", expected_benefit=0.5,
                             estimated_cost=Cost(tokens=0, seconds=0, usd=0), completion_criterion="done")


# ---------------- budget ----------------

def test_budget_caps_are_checked_before_the_work(env):
    s, _, led = env
    b = Budget(s, led, "t1", "foreground")
    for _ in range(s.budget.max_model_calls):
        b.reserve(100, "x")
    with pytest.raises(BudgetExceeded, match="model calls"):
        b.reserve(100, "x")
    b = Budget(s, led, "t2", "foreground")
    with pytest.raises(BudgetExceeded, match="cycle tokens"):
        b.reserve(s.budget.foreground_cycle_tokens + 1, "x")
    with pytest.raises(BudgetExceeded, match="cycle tokens"):  # SPEC 7.5 defaults bind background cycles
        Budget(s, led, "t2b", "background").reserve(s.budget.cycle_tokens + 1, "x")
    for _ in range(s.budget.max_tool_actions):
        b.take_tool()
    with pytest.raises(BudgetExceeded, match="tool actions"):
        b.take_tool()
    clock = Clock()
    b = Budget(s, led, "t3", "foreground", clock=clock)
    clock.t += s.budget.foreground_cycle_seconds
    with pytest.raises(BudgetExceeded, match="wall clock"):
        b.take_tool()
    b = Budget(s, led, "t4", "background", clock=clock)
    clock.t += s.budget.cycle_seconds
    with pytest.raises(BudgetExceeded, match="wall clock"):
        b.take_tool()


def test_rolling_day_background_cap_and_unknown_usage(env, tmp_path):
    s, _, led = env
    rid = led.reserve(None, "background", "earlier", s.budget.daily_background_tokens - 500)
    led.settle(rid, None)  # unknown usage keeps the full reservation
    assert led.tokens_used("background") == s.budget.daily_background_tokens - 500
    with pytest.raises(BudgetExceeded, match="background tokens today"):
        Budget(s, led, "t", "background").reserve(1000, "x")
    Budget(s, led, "t", "foreground").reserve(1000, "x")  # foreground does not draw on the background cap
    later = Ledger(tmp_path / "ops.sqlite3", clock=lambda: time.time() + 86401)
    assert later.tokens_used("background") == 0  # rolling window


def test_cycle_stops_when_the_model_call_budget_is_spent(env):
    s, layout, led = env
    r = Scripted()
    ctl = Controller(s, layout, led, reasoner=r)
    t = task(led, steps=[{"act": "respond"}] * (s.budget.max_model_calls + 2))
    assert ctl.run(t, OWNER) == TaskState.failed
    assert len(r.prompts) == s.budget.max_model_calls  # nothing sent past the cap
    got = led.get(t["id"])
    assert got["state"] == "failed" and "budget exceeded: model calls" in got["summary"]
    acts = led.acts(t["id"])
    assert acts[-1]["result"].status == ActStatus.failed and acts[-1]["critic"]["failure_category"] == "budget_exceeded"
    assert len([e for e in led.egress_log() if e["outcome"] == "sent"]) == s.budget.max_model_calls


# ---------------- egress door ----------------

def test_no_egress_refuses_before_anything_leaves(env):
    s, layout, led = env
    s = with_(s, "egress", no_egress=True)
    r = Scripted("never")
    with pytest.raises(EgressRefused):
        send(r, "secret prompt", s=s, budget=Budget(s, led, None, "foreground"), purpose="unit",
             memory_ids=["m1"], source_ids=["e1"])
    assert r.prompts == []
    (a,) = led.egress_log()
    assert a["outcome"] == "refused: no_egress" and json.loads(a["memory_ids"]) == ["m1"]
    t = task(led, steps=[{"act": "respond"}])
    assert Controller(s, layout, led, reasoner=r).run(t, OWNER) == TaskState.failed  # not retried: cannot help
    assert r.prompts == [] and "no_egress" in led.get(t["id"])["summary"]


def test_egress_audits_what_was_sent_and_reconciles_usage(env):
    s, _, led = env
    b = Budget(s, led, "t", "background")
    send(Scripted("hi", usage=(10, 5)), "p", s=s, budget=b, purpose="respond", memory_ids=["m1", "m2"],
         source_ids=["e"])
    (a,) = led.egress_log()
    assert (a["provider"], a["model"], a["purpose"], a["outcome"]) == ("scripted", "scripted-1", "respond", "sent")
    assert json.loads(a["memory_ids"]) == ["m1", "m2"] and a["tokens"] > 0
    assert led.tokens_used("background") == 15 and b.tokens == 15
    send(Scripted("hi", usage=None), "p", s=s, budget=b, purpose="respond")
    assert led.tokens_used("background") > 15 + s.cognition.response_max_tokens  # unknown usage: full reservation


# ---------------- no claim without a receipt ----------------

def act(a, status, kind=None, detail=None):
    return ActResult(id=uuid.uuid4(), proposal_id=uuid.uuid4(), act=a, operation="x", status=status,
                     receipt=receipt(kind, "ref") if kind else None, observed_cost=Cost(tokens=0, seconds=0, usd=0),
                     detail=detail)


def test_claims_need_a_same_turn_receipt():
    saved = act(ActType.record_memory, ActStatus.succeeded, ReceiptKind.memory_commit)
    ran = act(ActType.execute_authorized_task, ActStatus.succeeded, ReceiptKind.tool_run)
    text, v = check_claims("I've saved your preference. Anything else?", [])
    assert v == ["I've saved your preference."] and "not done" in text and "Anything else?" in text
    assert check_claims("I've saved your preference.", [saved])[1] == []
    assert check_claims("I ran the tests and they passed.", [])[1] and not check_claims("I ran the tests.", [ran])[1]
    assert check_claims("It has been scheduled for Friday.", [saved])[1]  # wrong receipt kind
    for offer in ("I can save that if you like.", "Shall I delete the old note?", "I haven't saved anything yet.",
                  "Want me to schedule it?"):
        assert check_claims(offer, [])[1] == [], offer
    failed = act(ActType.record_memory, ActStatus.failed, detail="not committed: unresolved")
    text, _ = check_claims("Here is the answer.", [failed])
    assert "[record_memory failed: not committed: unresolved]" in text
    pending = act(ActType.record_memory, ActStatus.waiting, detail="commit pending")
    text, v = check_claims("I saved it.", [pending])
    assert v and "[record_memory waiting: commit pending]" in text


def test_passive_voice_claim_without_a_receipt_is_not_delivered():
    # WP-25 regression (decisions.md #66): the subject list missed passive voice
    for claim in ("Your preference has been saved.", "The note has been deleted.", "The tests have been executed.",
                  "Your reminder's been scheduled for Friday.", "The deploy target is now updated to staging."):
        text, v = check_claims(claim, [])
        assert v == [claim] and claim not in text, claim
    for fine in ("Your preference was saved on Monday.", "Has it been saved? I can check.",
                 "Your preference has not been saved yet."):
        assert check_claims(fine, [])[1] == [], fine


def test_action_turn_status_is_rendered_from_the_act_results():
    # WP-25 (#67): on a turn with record_memory / execute_authorized_task acts the controller owns the status;
    # the model's own claim sentences are removed even when a receipt of that kind exists (it may name the wrong
    # target), and one line per act names the receipt
    saved = act(ActType.record_memory, ActStatus.succeeded, ReceiptKind.memory_commit).model_copy(
        update={"operation": "memory committed (created, v1, indexing pending)", "uncertainty": "indexing pending"})
    text, v = check_claims("I've saved your timezone as UTC. Anything else?", [saved])
    assert v == [] and "timezone" not in text and "Anything else?" in text
    assert "[record_memory succeeded: memory committed (created, v1, indexing pending); memory_commit receipt ref; " \
           "indexing pending]" in text
    ran = act(ActType.execute_authorized_task, ActStatus.failed, ReceiptKind.tool_run, detail="exit status 1")
    ran = ran.model_copy(update={"receipt": ran.receipt.model_copy(update={"exit_status": 1})})
    text, v = check_claims("The migration has been executed.", [ran])
    assert v == ["The migration has been executed."] and "migration" not in text
    assert "[execute_authorized_task failed: exit status 1]" in text
    pending = act(ActType.record_memory, ActStatus.waiting, detail="commit pending")
    text, v = check_claims("Your preference has been saved.", [pending])
    assert v and "has been saved" not in text and "[record_memory waiting: commit pending]" in text
    retrieved = act(ActType.retrieve_context, ActStatus.succeeded, ReceiptKind.retrieval)
    assert check_claims("Here is what I found.", [retrieved]) == ("Here is what I found.", [])  # not an action turn


def test_a_receipt_from_an_earlier_turn_does_not_support_a_claim(env, tmp_path):
    s, layout, led = env
    work = tmp_path / "work"
    work.mkdir()
    import sys
    s = with_(s, "tools", allowed_roots=[str(work)], allowlist=[sys.executable])
    run = {"act": "execute_authorized_task", "argv": [sys.executable, "-c", "pass"], "cwd": str(work),
           "grant": {"roots": [str(work)], "allowlist": [sys.executable]}}
    t1 = task(led, steps=[run])
    assert Controller(s, layout, led).run(t1, OWNER) == TaskState.succeeded
    assert led.acts(t1["id"])[0]["result"].receipt.kind == ReceiptKind.tool_run
    t2 = task(led, steps=[{"act": "respond"}])
    Controller(s, layout, led, reasoner=Scripted("I ran the tests and they passed.")).run(t2, OWNER)
    got = led.get(t2["id"])["summary"]
    assert "ran the tests" not in got and "no tool_run receipt" in got


def test_response_claim_is_corrected_before_delivery(env):
    s, layout, led = env
    t = task(led, steps=[{"act": "respond"}])
    Controller(s, layout, led, reasoner=Scripted("Done. I've saved that to memory for you.")).run(t, OWNER)
    got = led.get(t["id"])
    assert got["state"] == "succeeded" and "saved that" not in got["summary"] and "not done" in got["summary"]
    assert led.acts(t["id"])[0]["result"].detail == "1 unsupported claim(s) corrected"


def test_the_reasoner_is_told_which_memories_an_assistant_relayed(env):
    """WP-30: the same marker a client gets in its packet."""
    s, layout, led = env
    t = task(led)
    turn = Turn(t, Stimulus.model_validate(t["stimulus"]), Budget(s, led, t["id"], "foreground"), [Scope.project])
    item = {"record_version": 1, "kind": "semantic", "reason": "match", "score": 1.0}
    a, b = uuid.uuid4(), uuid.uuid4()
    turn.packet = ContextGetOut(items=[{**item, "memory_id": a, "content": "Gate is blue.", "source": "relayed by Codex"},
                                       {**item, "memory_id": b, "content": "Gate is tall."}],
                                conflicts=[], goals=[], continuity="", evidence_ids=[], token_count=0)
    model = Scripted("ok")
    Controller(s, layout, led, reasoner=model).h_respond(turn, prop(), {})
    assert f"- [{a}] Gate is blue. (relayed by Codex)\n- [{b}] Gate is tall.\n" in model.prompts[0]


# ---------------- repair ----------------

class M(BaseModel):
    conclusion: str
    score: int = 0
    tags: list[str] = []


def test_repair_asks_only_for_the_failing_piece():
    asks = []
    out, fails = parse_with_repair(M, '{"conclusion": "fine", "score": "high"}',
                                   lambda p: asks.append(p) or '{"score": 3}', 2)
    assert out == M(conclusion="fine", score=3) and fails == []
    assert len(asks) == 1 and "score" in asks[0] and "conclusion" not in asks[0]


def test_repair_is_bounded_then_drops_the_piece():
    asks = []
    out, fails = parse_with_repair(M, '{"conclusion": "fine", "score": "high", "tags": ["a"]}',
                                   lambda p: asks.append(p) or '{"score": "still bad"}', 2)
    assert len(asks) == 2 and out == M(conclusion="fine", tags=["a"]) and fails and fails[0].startswith("score")
    out, fails = parse_with_repair(M, '{"score": 1}', lambda p: '{"nope": 1}', 2)
    assert out is None and fails[0].startswith("conclusion")
    out, _ = parse_with_repair(M, "not json", lambda p: '{"conclusion": "fixed"}', 2)
    assert out == M(conclusion="fixed")


def test_real_model_reply_shapes_parse_and_the_schema_is_asked_for(env):
    """WP-16 incident: real reasoner replies arrived wrapped in a ```json fence / missing fields the prompt never
    named. The fence or a prose line around the object is tolerated; the prompt carries the JSON Schema; a repair
    turn names the failing field's schema (still without the original prompt)."""
    assert parse_with_repair(M, '```json\n{"conclusion": "ok"}\n```', lambda p: "", 2) == (M(conclusion="ok"), [])
    assert parse_with_repair(M, 'Here it is:\n{"conclusion": "ok", "score": 2}', lambda p: "", 2)[0].score == 2
    asks = []
    out, _ = parse_with_repair(M, '{"score": 1}', lambda p: asks.append(p) or '```json\n{"conclusion": "c"}\n```', 2)
    assert out == M(conclusion="c", score=1) and '"conclusion": {' in asks[0] and "score" not in asks[0].split("schema")[1]
    s, layout, led = env
    r = Scripted('```json\n{"conclusion": "fine"}\n```')
    ctl = Controller(s, layout, led, reasoner=r)
    t = task(led)
    turn = Turn(t, Stimulus.model_validate(t["stimulus"]), Budget(s, led, t["id"], "foreground"), [Scope.project])
    out, fails = ctl._ask(turn, "reflect_on_outcome", "compare", Controller._Reflect, [])
    assert out.conclusion == "fine" and fails == [] and '"conclusion"' in r.prompts[0] and "JSON Schema" in r.prompts[0]


def test_model_output_repair_goes_through_the_egress_door(env):
    s, layout, led = env
    r = Scripted('{"conclusion": 7}', '{"conclusion": "the check passed as expected"}')
    ctl = Controller(s, layout, led, reasoner=r)
    t = task(led)
    turn = Turn(t, Stimulus.model_validate(t["stimulus"]), Budget(s, led, t["id"], "foreground"), [Scope.project])
    out, fails = ctl._ask(turn, "reflect_on_outcome", "compare outcome to expectation", Controller._Reflect, [])
    assert out.conclusion == "the check passed as expected" and fails == [] and len(r.prompts) == 2
    assert "conclusion" in r.prompts[1] and "compare outcome" not in r.prompts[1]  # only the failing piece
    assert [e["purpose"] for e in led.egress_log()] == ["reflect_on_outcome:repair", "reflect_on_outcome"]


# ---------------- critic and defer ----------------

def test_critic_cannot_turn_a_failed_command_into_success(env):
    s, _, led = env
    b = Budget(s, led, "t", "foreground")
    bad = act(ActType.execute_authorized_task, ActStatus.succeeded, ReceiptKind.tool_run)  # a handler claiming success
    bad = bad.model_copy(update={"receipt": receipt(ReceiptKind.tool_run, "x", exit_status=1)})
    rep = critic(prop(ActType.execute_authorized_task), bad, b, set())
    assert not rep.passed and rep.failure_category == FailureCategory.nonzero_exit
    miss = act(ActType.respond, ActStatus.failed, detail="x")
    assert critic(prop(), miss, b, set()).failure_category == FailureCategory.check_failed
    with pytest.raises(ValidationError, match="requires a receipt"):  # success without a receipt cannot exist
        act(ActType.record_memory, ActStatus.succeeded)
    no_receipt = act(ActType.record_memory, ActStatus.succeeded, ReceiptKind.memory_commit).model_copy(
        update={"receipt": None})  # a handler bypassing validation still fails the critic
    assert critic(prop(), no_receipt, b, set()).failure_category == FailureCategory.missing_receipt
    ok = act(ActType.respond, ActStatus.succeeded, ReceiptKind.message_delivery)
    assert critic(prop(), ok, b, set()).passed
    stray = ok.model_copy(update={"evidence_ids": ["unknown-memory"]})
    assert critic(prop(), stray, b, set()).failure_category == FailureCategory.invalid_provenance


def test_defer_never_counts_as_completed_work(env):
    s, layout, led = env
    with pytest.raises(ValidationError):
        act(ActType.defer, ActStatus.succeeded, ReceiptKind.schedule)
    t = task(led, steps=[{"act": "defer", "reason": "busy"}])
    assert Controller(s, layout, led).run(t, OWNER) == TaskState.queued
    got = led.get(t["id"])
    assert got["state"] == "queued" and got["attempts"] == 0 and got["not_before"] > t["not_before"]
    assert [a["result"].status for a in led.acts(t["id"])] == [ActStatus.deferred]
    assert led.counts().get("succeeded", 0) == 0


def test_model_handlers_wait_without_a_reasoner(env):
    s, layout, led = env
    for a in ("respond", "consolidate", "reflect_on_outcome"):
        t = task(led, steps=[{"act": a}])
        assert Controller(s, layout, led).run(t, OWNER) == TaskState.waiting
        got = led.get(t["id"])
        assert got["state"] == "waiting" and "no reasoner" in got["summary"]
    t = task(led, steps=[{"act": "plan_goal"}, {"act": "propose_procedure"}])
    Controller(s, layout, led).run(t, OWNER)
    assert [a["result"].status for a in led.acts(t["id"])] == [ActStatus.skipped, ActStatus.skipped]
    summary = led.get(t["id"])["summary"]  # plan_goal (WP-11) and propose_procedure (WP-15) need daemon services
    assert led.get(t["id"])["state"] == "succeeded" and "no goal service" in summary and "no learning service" in summary


def test_working_self_drives_the_default_plan(env, tmp_path):
    from humanai.selfstate import SelfState, Signal, SignalKind
    s, layout, led = env
    ss = SelfState(s, layout)
    t = task(led)
    assert Controller(s, layout, led, selfstate=ss).run(t, OWNER) == TaskState.waiting  # respond, no reasoner
    for i in range(3):
        ss.observe(Signal(kind=SignalKind.conflict, evidence_id=f"ev-{i}", at=datetime.now(timezone.utc)))
    t = task(led, content="which deploy target?")
    assert Controller(s, layout, led, selfstate=ss).run(t, OWNER) == TaskState.succeeded
    (a,) = led.acts(t["id"])
    assert a["result"].act == ActType.clarify and led.get(t["id"])["summary"].startswith("Before I act")
    assert any(c.evidence_id == t["stimulus"]["id"] for c in ss.state.trace)  # the request is traced with evidence


# ---------------- ledger ----------------

def test_ledger_dedup_cancel_and_restart_reconciliation(env):
    s, _, led = env
    stim = stimulus(StimulusKind.authorized_task, "ns", Scope.project, "x")
    a, new = led.submit("ns", "foreground", stim, {}, dedup_key="k1")
    b, again = led.submit("ns", "foreground", stim, {}, dedup_key="k1")
    assert new and not again and a["id"] == b["id"]
    assert led.request_cancel(a["id"]) == TaskState.cancelled and led.lease(a["id"], OWNER, 300) is None
    idem = task(led, idempotent=True)
    nonidem = task(led, idempotent=False)
    done = task(led, idempotent=True)
    led.add_act(done["id"], act(ActType.execute_authorized_task, ActStatus.succeeded, ReceiptKind.tool_run),
                publish={"namespace": "ns", "scope": "project", "content": "ran"})
    assert led.request_cancel(nonidem["id"]) == TaskState.leased and led.cancel_requested(nonidem["id"])
    out = {r["task_id"]: r for r in led.reconcile_after_restart("new-owner")}
    assert out[idem["id"]]["to"] == "queued"
    assert out[nonidem["id"]]["to"] == "cancelled"
    assert out[done["id"]]["to"] == "interrupted" and "execution finished" in out[done["id"]]["why"]
    assert [t["id"] for t in led.pending_publications()] == [done["id"]]
    assert led.get(idem["id"])["attempts"] == 1


def test_complete_is_owner_checked(env):
    s, _, led = env
    t = task(led)
    assert not led.complete(t["id"], "someone-else", TaskState.succeeded, "x")
    assert led.complete(t["id"], OWNER, TaskState.succeeded, "x")
    assert not led.complete(t["id"], OWNER, TaskState.failed, "again")  # terminal stays terminal


def test_cycles_feed_measured_load_into_the_working_self(env):
    from humanai.selfstate import SelfState
    s, layout, led = env
    ss = SelfState(s, layout)
    t = task(led, steps=[{"act": "respond"}])
    Controller(with_(s, "egress", no_egress=True), layout, led, reasoner=Scripted(), selfstate=ss).run(t, OWNER)
    # load decays toward 0 (30-min half-life) between the measurement and this read; 0.01 is ~26 s of decay,
    # far from the 0.5 step between 1-of-1 and 1-of-2, so slow machines pass and a wrong fraction still fails
    assert ss.state.appraisal.load == pytest.approx(1.0, abs=0.01)  # 1 of 1 recent tasks failed
    assert any(c.evidence_id == t["id"] and "load" in c.change for c in ss.state.trace)
    t = task(led, steps=[{"act": "clarify"}])
    Controller(s, layout, led, selfstate=ss).run(t, OWNER)
    assert ss.state.appraisal.load == pytest.approx(0.5, abs=0.01)  # 1 of 2
