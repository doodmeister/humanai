"""WP-02 contract tests: shapes, invariants, versions, and docs/contracts.md drift."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from humanai import contracts as c
from humanai.contracts import gen

pytestmark = pytest.mark.unit

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
COST = {"tokens": 0, "seconds": 0.0, "usd": 0.0}


def memory(**kw):
    d = dict(
        id=uuid4(), record_version=1, namespace="ns", scope="user", kind="semantic",
        content="User prefers tabs.", event_time=NOW, recorded_time=NOW,
        provenance={"source_actor": "user", "source_type": "chat"},
        epistemic_status="user_asserted", confidence=0.9, importance=0.5, salience=0.5,
        access={"access_count": 0}, lifecycle="active", revision={},
        indexing={"content_version": 1, "status": "pending"},
        retention={"sensitivity": "normal", "protected": False}, attribution={"mode": "direct"},
    )
    d.update(kw)
    return c.MemoryRecord(**d)


def goal(**kw):
    d = dict(
        id=uuid4(), version=1, description="ship WP-02", owner="user", namespace="ns", scope="project",
        authorization="granted", priority=0.5, success_criteria=["tests pass"], status="active",
        created_at=NOW, updated_at=NOW,
    )
    d.update(kw)
    return c.Goal(**d)


def proposal(act="retrieve_context"):
    return c.CognitiveProposal(
        id=uuid4(), act=act, scope="user", reason="r", expected_benefit=0.5,
        estimated_cost=COST, completion_criterion="packet built")


def step(sid, deps=()):
    return c.PlanStep(step_id=sid, proposal=proposal(), depends_on=list(deps), expected_output="o",
                      completion_checks=["c"],
                      execution_policy={"timeout_seconds": 1, "max_attempts": 1, "idempotent": True})


def act(**kw):
    d = dict(id=uuid4(), proposal_id=uuid4(), act="record_memory", operation="neo4j commit",
             status="succeeded", observed_cost=COST,
             receipt={"id": "r1", "kind": "memory_commit", "ref": "m1", "recorded_at": NOW})
    d.update(kw)
    return c.ActResult(**d)


SAMPLES = {
    c.MemoryRecord: memory,
    c.Goal: goal,
    c.Stimulus: lambda: c.Stimulus(id=uuid4(), kind="user_turn", namespace="ns", scope="session",
                                   occurred_at=NOW, content="hi"),
    c.CognitiveProposal: proposal,
    c.CognitivePlan: lambda: c.CognitivePlan(id=uuid4(), stimulus_id=uuid4(), steps=[step("a"), step("b", ["a"])],
                                             budget_reservation=COST, stop_conditions=["budget"]),
    c.ActResult: act,
    c.CriticReport: lambda: c.CriticReport(id=uuid4(), act_result_id=uuid4(), passed=True,
                                           checked_criteria=[{"criterion": "x", "passed": True}],
                                           confidence_change=0.1, recommended_next="none"),
    c.Reflection: lambda: c.Reflection(id=uuid4(), evidence_ids=["e1"], conclusion="c", is_hypothesis=True,
                                       validation_status="unvalidated", created_at=NOW),
    c.PendingRequest: lambda: c.PendingRequest(id=uuid4(), kind="approval", action="write", target="f.py",
                                               requesting_run_id="run1", created_at=NOW,
                                               expires_at=NOW + timedelta(minutes=15), status="pending"),
    c.ProviderEvent: lambda: c.ProviderEvent(type="text_delta", provider="claude", run_id="r", seq=0, at=NOW,
                                             text="he"),
    c.ClientProfile: lambda: c.ClientProfile(profile_id=uuid4(), client_kind="codex", namespace="ns",
                                             allowed_scopes=["user"], created_at=NOW),
    c.ErrorEnvelope: lambda: c.ErrorEnvelope(error={"code": "version_conflict", "message": "stale",
                                                    "retryable": False, "details": {"current_version": 3}}),
    c.ExtractionOutput: lambda: c.ExtractionOutput(candidates=[{
        "kind": "reported", "statement": "Sam prefers Logic.", "quote": "Sam says she prefers Logic.",
        "attribution": {"mode": "reported", "speaker": "Sam", "about": "Sam"}}]),
    c.ExtractionCandidate: lambda: c.ExtractionCandidate(
        id=uuid4(), event_id=uuid4(), n=1, kind="fact", statement="The user masters in REAPER.", quote="I master in REAPER.",
        attribution={"mode": "direct"}, span=(0, 19), disposition="pending"),
    c.EntityAlias: lambda: alias(),
    c.MergePreview: lambda: c.MergePreview(
        action="merge", applied=False, alias=alias(), memories={"person:sam": 1, "person:sam_lee": 1},
        conflicts=[{"predicate": "lives_in", "values": ["Austin", "Denver"], "memory_ids": [uuid4(), uuid4()],
                    "question": "For person:sam_lee lives_in: is it 'Austin' or 'Denver'?"}]),
}


def alias():
    return c.EntityAlias(id=uuid4(), namespace="ns", scope="project", alias="person:sam", canonical="person:sam_lee",
                         version=1, lifecycle="active", created_at=datetime.now(timezone.utc))


@pytest.mark.parametrize("model", c.CONTRACTS, ids=lambda m: m.__name__)
def test_round_trip_and_version(model):
    obj = SAMPLES[model]()
    assert type(obj).model_validate_json(obj.model_dump_json()) == obj
    assert c.version_of(model) >= 1 and obj.contract_version == c.version_of(model)
    with pytest.raises(ValidationError):
        model.model_validate({**obj.model_dump(), "contract_version": 999})
    with pytest.raises(ValidationError, match="extra"):
        model.model_validate({**obj.model_dump(), "unexpected": 1})


def test_every_mcp_tool_model_is_versioned_and_strict():
    for i, o in c.MCP_TOOLS.values():
        for m in (i, o):
            assert c.version_of(m) >= 1
            assert m.model_config["extra"] == "forbid"


def test_mcp_tool_set_matches_spec():
    assert set(c.MCP_TOOLS) == {
        "context_get", "memory_search", "memory_get", "experience_record", "memory_correct",
        "goal_upsert", "goal_status", "outcome_record", "cognition_request", "cognition_status",
        "cognition_cancel"}


def test_namespace_is_never_a_tool_argument():
    for i, _ in c.MCP_TOOLS.values():
        assert "namespace" not in i.model_json_schema().get("properties", {}), i.__name__


def test_datetimes_must_be_aware_and_become_utc():
    with pytest.raises(ValidationError):
        memory(event_time=datetime(2026, 1, 1))
    m = memory(event_time=datetime(2026, 1, 1, 9, tzinfo=timezone(timedelta(hours=9))))
    assert m.event_time == datetime(2026, 1, 1, 0, tzinfo=timezone.utc) and m.event_time.utcoffset() == timedelta(0)


def test_memory_record_has_spec4_field_groups():
    f = set(c.MemoryRecord.model_fields)
    assert {"id", "schema_version", "record_version", "namespace", "scope", "kind", "content", "summary",
            "entity_refs", "tags", "event_time", "recorded_time", "valid_from", "valid_to", "provenance",
            "epistemic_status", "confidence", "importance", "salience", "affect", "access", "lifecycle",
            "revision", "indexing", "retention"} <= f
    assert {"source_actor", "source_type", "source_event_ids", "source_memory_ids", "source_artifact_refs",
            "evidence_excerpt", "content_hash"} <= set(c.Provenance.model_fields)
    assert {e.value for e in c.EpistemicStatus} == {"observed", "user_asserted", "tool_verified", "inferred",
                                                    "hypothetical", "generated_summary"}
    assert {e.value for e in c.Lifecycle} == {"candidate", "active", "disputed", "superseded", "archived", "deleted"}
    assert len(c.MemoryKind) == 8


@pytest.mark.parametrize("bad", [
    {"confidence": 1.5}, {"importance": -0.1}, {"affect": {"valence": -2, "intensity": 0.5}},
    {"valid_from": NOW, "valid_to": NOW - timedelta(days=1)},
    {"lifecycle": "superseded"}, {"kind": "dream"}, {"record_version": 0},
])
def test_memory_record_rejects(bad):
    with pytest.raises(ValidationError):
        memory(**bad)


def test_memory_cannot_supersede_itself():
    i = uuid4()
    with pytest.raises(ValidationError, match="itself"):
        memory(id=i, revision={"supersedes": [i]})


def test_goal_statuses_and_self_reference():
    assert {s.value for s in c.GoalStatus} == {"proposed", "active", "blocked", "paused", "succeeded",
                                               "failed", "cancelled"}
    i = uuid4()
    with pytest.raises(ValidationError, match="itself"):
        goal(id=i, depends_on=[i])
    with pytest.raises(ValidationError):
        goal(success_criteria=[])


def test_plan_rejects_unknown_deps_cycles_duplicates():
    base = dict(id=uuid4(), stimulus_id=uuid4(), budget_reservation=COST, stop_conditions=["s"])
    with pytest.raises(ValidationError, match="unknown"):
        c.CognitivePlan(**base, steps=[step("a", ["zz"])])
    with pytest.raises(ValidationError, match="cycle"):
        c.CognitivePlan(**base, steps=[step("a", ["b"]), step("b", ["a"])])
    with pytest.raises(ValidationError, match="duplicate"):
        c.CognitivePlan(**base, steps=[step("a"), step("a")])


def test_act_result_no_claim_without_receipt_and_defer_never_succeeds():
    with pytest.raises(ValidationError, match="receipt"):
        act(receipt=None)
    with pytest.raises(ValidationError, match="defer"):
        act(act="defer")
    with pytest.raises(ValidationError, match="only defer"):
        act(status="deferred", receipt=None)
    with pytest.raises(ValidationError, match="detail"):
        act(status="waiting", receipt=None)
    assert act(act="defer", status="deferred", receipt=None).status == "deferred"
    assert c.ActType.__members__.keys() >= {"retrieve_context", "inspect_conflict", "clarify", "respond",
                                             "record_memory", "consolidate", "reflect_on_outcome",
                                             "propose_procedure", "plan_goal", "execute_authorized_task", "defer"}


def test_critic_cannot_pass_a_failed_criterion():
    with pytest.raises(ValidationError):
        c.CriticReport(id=uuid4(), act_result_id=uuid4(), passed=True,
                       checked_criteria=[{"criterion": "exit 0", "passed": False}],
                       confidence_change=0, recommended_next="retry")
    with pytest.raises(ValidationError, match="failure_category"):
        c.CriticReport(id=uuid4(), act_result_id=uuid4(), passed=False,
                       checked_criteria=[{"criterion": "exit 0", "passed": False}],
                       confidence_change=0, recommended_next="retry")


def test_error_envelope_codes_and_rules():
    assert {e.value for e in c.ErrorCode} == {"unauthenticated", "scope_denied", "not_found", "invalid_argument",
                                              "version_conflict", "unavailable", "degraded", "budget_exceeded",
                                              "disabled"}
    with pytest.raises(ValidationError, match="current_version"):
        c.ErrorEnvelope(error={"code": "version_conflict", "message": "m", "retryable": False})
    with pytest.raises(ValidationError, match="missing_capability"):
        c.ErrorEnvelope(error={"code": "degraded", "message": "m", "retryable": True})
    with pytest.raises(ValidationError):
        c.ErrorEnvelope(error={"code": "teapot", "message": "m", "retryable": False})


def test_provider_event_types_and_required_fields():
    assert {e.value for e in c.ProviderEventType} == {
        "run_started", "text_delta", "tool_started", "tool_result", "approval_required", "input_required",
        "usage", "completed", "failed", "cancelled", "interrupted"}
    with pytest.raises(ValidationError, match="error"):
        c.ProviderEvent(type="interrupted", provider="codex", run_id="r", seq=1, at=NOW)
    with pytest.raises(ValidationError, match="request"):
        c.ProviderEvent(type="approval_required", provider="codex", run_id="r", seq=1, at=NOW)


def test_task_states_cover_waiting_and_publication():
    assert {"waiting_for_approval", "waiting_for_input", "interrupted"} <= {s.value for s in c.TaskState}
    assert {"pending", "published"} <= {s.value for s in c.PublicationState}


def test_client_profile_requires_a_scope_and_has_no_token():
    assert "token" not in " ".join(c.ClientProfile.model_fields)
    with pytest.raises(ValidationError):
        c.ClientProfile(profile_id=uuid4(), client_kind="codex", namespace="ns", allowed_scopes=[], created_at=NOW)


def test_docs_contracts_md_matches_code():
    assert gen.DOC.read_text(encoding="utf-8") == gen.render(), "run: uv run python -m humanai.contracts.gen"


def test_a_correction_closes_or_moves_a_commitment_not_both():
    base = {"memory_id": uuid4(), "correction": "x", "expected_version": 1}
    assert c.MemoryCorrectIn(**base).close is None
    assert c.MemoryCorrectIn(**base, close="cancelled").close == "cancelled"
    with pytest.raises(ValidationError):
        c.MemoryCorrectIn(**base, close="completed", due_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(ValidationError):
        c.MemoryCorrectIn(**base, close="forgotten")


def test_a_record_written_before_questions_is_still_readable():
    old = next(o.model_dump(mode="json") for o in [memory()])
    old.pop("questions")
    assert c.MemoryRecord.model_validate({**old, "contract_version": 2}).questions == []


def test_questions_are_few_short_and_not_blank():
    ev = {"content": "The ledger is in NetSuite.", "occurred_at": "2026-12-28T09:00:00Z", "source_actor": "user"}
    assert c.ExperienceEvent.model_validate({**ev, "questions": [" What ERP do we use? "]}).questions == [
        "What ERP do we use?"]
    for bad in (["a?"] * 4, ["  "], ["x" * 301]):
        with pytest.raises(ValidationError):
            c.ExperienceEvent.model_validate({**ev, "questions": bad})
