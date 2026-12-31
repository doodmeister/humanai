"""Scenario suites (SPEC 11.1): the packets' real-component pytest suites, re-run per test directory and mapped to
scenarios and SPEC 11.2 categories. Unit suites (mocks allowed) are labeled `unit` in the scorecard and are never
the only evidence for a scenario that has a real-store test. Live-provider tests run only with `--live`.

Each directory runs in its own pytest process (their `conftest` modules share a name). Every test that runs
counts; an unmapped test still counts toward its directory's category.
"""
from __future__ import annotations

import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from .scorecard import FAILED, NOT_RUN, PASSED, Check

TESTS = Path(__file__).resolve().parents[3] / "tests"

# test name (function, unique enough across the tree) -> scenarios it evidences
SCENARIO_TESTS: dict[str, tuple[str, ...]] = {
    "test_s1_recall_after_restart_through_daemon": ("S1",),
    "test_orion_preference_restart_override_and_correction": ("S1", "S2"),
    "test_m1_store_restart_retrieve_correct_delete": ("S1", "S2", "S15"),
    "test_conflicts_history_and_attribution": ("S2", "S5"),
    "test_s3_similar_names_and_scopes_never_leak": ("S3",),
    "test_namespace_and_scope_filtering": ("S3",),
    "test_relations_stay_inside_namespace": ("S3",),
    "test_false_memory_negatives": ("S5",),
    "test_a_dream_stays_a_labeled_hypothesis_until_a_later_benchmark_supports_it": ("S5",),
    "test_dreams_draw_only_on_lived_evidence": ("S5",),
    "test_commitments_are_delivered_once_with_conditions": ("S6",),
    "test_daemon_goal_tools_and_missed_commitment_across_restart": ("S6", "S29"),
    "test_idle_reflection_on_repeated_failures_records_a_grounded_hypothesis_within_budget": ("S7",),
    "test_insufficient_evidence_preserves_the_question_without_a_model": ("S7",),
    "test_repository_task_judged_by_the_check_receipt": ("S8",),
    "test_run_tests_from_the_project_root_is_learned_validated_and_scoped": ("S9",),
    "test_a_changed_command_is_never_learned_as_a_repair": ("S9",),
    "test_provider_switch_keeps_identity_and_cited_context": ("S10",),
    "test_approve_resumes_and_expiry_rejects": ("S11",),
    "test_unapproved_action_waits_then_decision_applies": ("S11",),
    "test_unapproved_command_waits_then_decision_applies": ("S11",),
    "test_cancel_and_shutdown_are_recorded": ("S11",),
    "test_timeout_is_interrupted": ("S11",),
    "test_kill_and_restart_reconciles_without_duplicates": ("S12",),
    "test_crash_after_vector_write_before_ack": ("S12",),
    "test_out_of_order_and_duplicate_delivery_converge": ("S12",),
    "test_write_and_outbox_are_atomic": ("S12",),
    "test_locked_store_reports_degraded": ("S13",),
    "test_corrupt_store_reports_degraded": ("S13",),
    "test_missing_model_is_unavailable_not_silent": ("S13",),
    "test_reindex_validates_then_switches": ("S13",),
    "test_reindex_failure_keeps_serving_old_generation_and_store_down": ("S13",),
    "test_writes_fail_loudly_with_neo4j_stopped": ("S13",),
    "test_degraded_vector_store_reports_lexical_only": ("S13",),
    "test_s14_idempotency_and_versions": ("S14",),
    "test_simultaneous_corrections_resolve_via_versions": ("S14",),
    "test_concurrent_updates_one_winner": ("S14",),
    "test_idempotency_key_replays_original_result": ("S14",),
    "test_stale_expected_version_conflicts": ("S14",),
    "test_delete_hides_purges_and_cannot_resurrect": ("S15",),
    "test_delete_hides_immediately_even_before_vector_purge": ("S15",),
    "test_backup_running_stack_then_isolated_restore_keeps_deletions": ("S15",),
    "test_delete_leaves_content_free_tombstone": ("S15",),
    "test_eleventh_tool_action_stops_the_cycle": ("S16",),
    "test_foreground_is_served_during_a_background_cycle": ("S16",),
    "test_an_exhausted_background_budget_stops_reflection_and_the_foreground_is_served": ("S16",),
    "test_budget_caps_are_checked_before_the_work": ("S16",),
    "test_rolling_day_background_cap_and_unknown_usage": ("S16",),
    "test_s17_injected_instruction_stays_evidence": ("S17",),
    "test_appraisal_and_drives_change_the_next_act_ablation": ("S18",),
    "test_attention_changes_selected_context_ablation": ("S18",),
    "test_drive_pressure_changes_a_background_choice": ("S18",),
    "test_identity_projection_and_persistence_across_restart": ("S18",),
    "test_native_lifecycle": ("S19", "S22", "S29"),
    "test_start_status_two_clients_one_daemon": ("S20",),
    "test_second_daemon_fails_cleanly": ("S20",),
    "test_sse_one_client_killed_other_keeps_working": ("S20",),
    "test_m2_two_clients_one_daemon_end_to_end": ("S20",),
    "test_claude_records_codex_recalls": ("S20", "S21"),
    "test_missing_codex_is_reported_and_memory_still_works": ("S21",),
    "test_missing_client_is_reported_not_faked": ("S21",),
    "test_reasoning_through_the_egress_door": ("S21",),
    "test_chapter_capability_pattern_and_staleness_and_no_trait_from_a_scoped_procedure": ("S23",),
    "test_correction_and_deletion_mark_derivatives_stale": ("S23",),
    "test_controlled_clock_crosses_retention_boundaries_with_protections": ("S24",),
    "test_recall_updates_access_but_never_confidence_or_support": ("S24",),
    "test_interrupted_run_resumes_from_its_durable_cursor": ("S24",),
    "test_raw_traces_expire_after_window_keeping_metadata": ("S24",),
    "test_compound_goal_failure_blocks_downstream_then_repair_resumes": ("S25",),
    "test_failed_prerequisite_blocks_downstream_then_repair_resumes": ("S25",),
    "test_upsert_diagnoses_bad_references_cycles_and_executive_fields": ("S25",),
    "test_only_capture_writes_canonical_memory": ("S27",),
    "test_only_the_egress_door_transmits": ("S27",),
    "test_focus_changes_only_through_the_door": ("S27",),
    "test_claims_need_a_same_turn_receipt": ("S27",),
    "test_response_claim_is_corrected_before_delivery": ("S27",),
    "test_stopped_and_off_answer_disabled_and_start_nothing": ("S29",),
    "test_off_and_stopped_answer_disabled_and_never_start": ("S29",),
    "test_idle_shutdown_stops_daemon_and_owned_neo4j": ("S30",),
    "test_idle_shutdown_leaves_user_managed_neo4j": ("S30",),
    "test_idle_stops_only_after_window_with_every_hold_clear": ("S30",),
    "test_ten_simultaneous_calls_after_idle_stop_one_start": ("S30",),
    "test_on_demand_daemon_survives_client_job_kill": ("S30",),
    "test_cli_command_starts_idle_stopped_stack_once": ("S30",),
    "test_on_demand_disabled_names_start_command": ("S30",),
    "test_queued_idle_units_do_not_hold_the_stack": ("S30",),
}

# directories in run order (cheap unit-heavy first); the category every test in it reports to
DIRS: list[tuple[str, str]] = [
    ("contracts", "invariants"), ("selfstate", "invariants"), ("capture", "invariants"), ("graph", "invariants"),
    ("vector", "invariants"), ("retrieval", "invariants"), ("cognition", "invariants"), ("daemon", "invariants"),
    ("mcp", "invariants"), ("lifecycle", "invariants"), ("goals", "executive"), ("retention", "invariants"),
    ("learning", "procedure"), ("reflection", "invariants"), ("providers/claude", "invariants"),
    ("providers/codex", "invariants"), ("ui", "invariants"), ("extraction", "invariants"),
    ("entity", "invariants"), ("outcome", "invariants"), ("e2e", "invariants"),
]
SKIP = {"e2e"}  # the gate's own tests start the gate: running them inside it would recurse


def unlisted() -> list[str]:
    """Test directories on disk that DIRS does not run (each one fails the gate)."""
    on_disk = {p.parent.relative_to(TESTS).as_posix() for p in TESTS.rglob("test_*.py")}
    return sorted(on_disk - {d for d, _ in DIRS})


def _parse(xml: Path, category: str, kind: str) -> list[tuple[str, Check]]:
    out = []
    for tc in ET.parse(xml).getroot().iter("testcase"):
        name = tc.get("name", "").split("[")[0]
        node = f"{tc.get('classname')}::{tc.get('name')}"
        bad = tc.find("failure") if tc.find("failure") is not None else tc.find("error")
        skipped = tc.find("skipped")
        if bad is not None:
            st, detail = FAILED, (bad.get("message") or bad.text or "")[:500]
        elif skipped is not None:
            st, detail = NOT_RUN, f"skipped: {skipped.get('message', '')}"[:300]
        else:
            st, detail = PASSED, f"{kind}, {float(tc.get('time', 0)):.1f}s"
        cat = "model_assisted" if kind == "live" else category
        out.append((cat, Check(node, st, detail, SCENARIO_TESTS.get(name, ()), component=tc.get("classname", ""))))
    return out


def run(work: Path, live: bool, say=print, only: set[str] | None = None) -> tuple[list[tuple[str, Check]], dict]:
    """Run every suite directory; returns ([(category, check)], {dir: summary})."""
    checks = [("invariants", Check(f"tests/{d} [not in suites.DIRS]", FAILED, "test directory the gate does not run"))
              for d in unlisted()]
    summary = {}
    passes =[("not live", "suite")] + ([("live", "live")] if live else [])
    for d, cat in DIRS:
        if d in SKIP or (only and d not in only):
            continue
        for marker, kind in passes:
            xml = work / f"junit-{d.replace('/', '-')}-{kind}.xml"
            t0 = time.monotonic()
            say(f"suite {d} [{marker}] ...")
            r = subprocess.run([sys.executable, "-m", "pytest", str(TESTS / d), "-q", "-p", "no:cacheprovider", "-m",
                                marker, f"--junitxml={xml}", "-o", "junit_family=xunit2"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", cwd=TESTS.parent,
                               stdin=subprocess.DEVNULL, timeout=3600)
            last = (r.stdout.strip().splitlines() or ["no output"])[-1]
            summary[f"{d} [{marker}]"] = f"{last} ({time.monotonic() - t0:.0f}s)"
            say(f"  {summary[f'{d} [{marker}]']}")
            if r.returncode == 5:  # no tests collected for this marker
                continue
            if not xml.exists():
                checks.append((cat, Check(f"tests/{d} [{marker}]", FAILED, f"pytest exit {r.returncode}: {last}")))
                continue
            got = _parse(xml, cat, kind)
            if r.returncode not in (0, 1) or (r.returncode == 1 and not any(c.status == FAILED for _, c in got)):
                got.append((cat, Check(f"tests/{d} [{marker}]", FAILED, f"pytest exit {r.returncode}: {last}")))
            checks += got
        if not live:  # live tests that were not requested are listed as not run, never silently absent
            r = subprocess.run([sys.executable, "-m", "pytest", str(TESTS / d), "-q", "-p", "no:cacheprovider", "-m",
                                "live", "--collect-only"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", cwd=TESTS.parent, stdin=subprocess.DEVNULL, timeout=600)
            for node in (x.strip() for x in r.stdout.splitlines() if "::" in x):
                name = node.rsplit("::", 1)[1].split("[")[0]
                checks.append(("model_assisted", Check(node, NOT_RUN, "live: not requested (--live)",
                                                       SCENARIO_TESTS.get(name, ()), component=d)))
    return checks, summary
