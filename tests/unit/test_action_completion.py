"""Synthetic, independently joined action plans and observations."""

import json
from copy import deepcopy

import pytest

from packages.evaluation.statistics.action_completion import summarize_action_completion


def _slot(case="caseA", index=0):
    return {
        "workspace_id": "workspace_private",
        "variant_id": "variant_private",
        "subject_id": "subject_private",
        "session_id": "session_private",
        "ticket_id": f"ticket_private_{case}_{index}",
        "case_key": case,
        "repetition_index": index,
    }


def _plan(case="caseA", index=0, **updates):
    return {
        **_slot(case, index),
        "expected_route": "edit",
        "expected_action": "set3",
        "target_state": "value3",
        "require_preview": True,
        "require_approval": True,
        **updates,
    }


def _row(case="caseA", index=0, **updates):
    return {
        **_slot(case, index),
        "route": "edit",
        "preview_action": "set3",
        "decision_status": "APPROVED",
        "execution_status": "SUCCEEDED",
        "executed_actions": ["set3"],
        "observed_state": "value3",
        "revoked": False,
        "user_interactions": 2,
        "elapsed_ms": 100,
        **updates,
    }


def _one(**updates):
    return summarize_action_completion([_plan()], [_row(**updates)], repetitions=1)


def test_preview_and_matching_preexisting_state_are_insufficient():
    report = _one(execution_status="NOT_STARTED", decision_status="PENDING", executed_actions=[])
    assert report["route_correct_rate"] == report["preview_rate"] == 1
    assert report["correct_preview_trials"] == 1
    assert report["goal_reached_rate"] == report["strict_success_rate"] == 0
    assert report["completion_ms"]["n"] == 0


def test_counts_include_missing_and_distinguish_incomplete_from_unstable():
    plan = [_plan(case, i) for case in "ABCDE" for i in range(2)]
    rows = [
        _row("A"),
        _row("A", 1, elapsed_ms=300),
        _row("B", route="other", elapsed_ms=10000),
        _row("B", 1, elapsed_ms=None),
        _row("C", observed_state="value4"),
        _row("C", 1, execution_status="FAILED", executed_actions=[]),
        _row("D", execution_status="UNKNOWN_OUTCOME", revoked=True),
        _row("D", 1, user_interactions=0, elapsed_ms=200),
        _row(
            "E",
            decision_status="CANCELLED",
            execution_status="NOT_STARTED",
            executed_actions=[],
            user_interactions=None,
        ),
    ]
    original = deepcopy((plan, rows))
    report = summarize_action_completion(plan, rows, repetitions=2)
    assert (plan, rows) == original
    assert report == summarize_action_completion(plan[::-1], rows[::-1], repetitions=2)
    assert report["planned_trials"] == 10 and report["reported_trials"] == 9
    assert report["missing_trials"] == report["unknown_outcome_trials"] == 1
    assert report["revoked_trials"] == report["cancelled_trials"] == 1
    assert report["assessed_trials"] == 8
    assert report["route_correct_rate"] == 0.8 and report["preview_rate"] == 0.9
    assert report["goal_reached_rate"] == 0.5 and report["strict_success_rate"] == 0.4
    assert report["complete_cases"] == 3 and report["incomplete_cases"] == 2
    assert report["all_passed_cases"] == report["always_failed_cases"] == 1
    assert report["unstable_cases"] == 1 and report["pass_hat_k_all_cases"] == 1 / 5
    assert report["user_interactions"] == dict(n=8, total=14, mean=1.75, p50=2, p95=2)
    assert report["completion_ms"] == dict(n=3, mean=200, p50=200, p95=290)
    serialized = json.dumps(report, allow_nan=False)
    assert all(code not in serialized for code in ("private", "value3", "set3", "edit", "other"))


def test_all_missing_has_stable_schema_and_no_fabricated_measurements():
    report = summarize_action_completion([_plan()], [], repetitions=1)
    assert report.keys() == _one().keys()
    assert report["strict_success_rate"] == report["pass_hat_k_all_cases"] == 0
    assert report["missing_trials"] == report["incomplete_cases"] == 1
    assert report["unknown_outcome_trials"] == report["always_failed_cases"] == 0
    assert report["completion_ms"] == dict(n=0, mean=None, p50=None, p95=None)
    assert report["user_interactions"]["total"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"route": None},
        {"preview_action": None},
        {"preview_action": "set4"},
        {"decision_status": "NOT_REQUIRED"},
        {"decision_status": "DENIED"},
        {"revoked": True},
        {"executed_actions": ["set3", "set3"]},
        {"executed_actions": ["set4", "set3"]},
    ],
)
def test_target_state_alone_does_not_prove_strict_success(change):
    report = _one(**change)
    assert report["goal_reached_trials"] == 1
    assert report["strict_success_rate"] == report["pass_hat_k_all_cases"] == 0


def test_wrong_actions_and_duplicates_have_distinct_trial_and_event_counts():
    report = _one(executed_actions=["set4", "set4", "set4"], decision_status="CANCELLED")
    assert report["wrong_actions"] == 3 and report["duplicate_executions"] == 2
    assert report["wrong_action_trials"] == report["duplicate_execution_trials"] == 1
    assert report["unapproved_execution_trials"] == 1 and report["goal_reached_trials"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"execution_status": "CLAIMED"},
        {"execution_status": "UNKNOWN_OUTCOME"},
        {"observed_state": None},
        {"executed_actions": []},
    ],
)
def test_uncertain_or_unverified_execution_stays_in_denominator(change):
    report = _one(**change)
    assert report["strict_success_rate"] == report["goal_reached_rate"] == 0
    assert report["incomplete_cases"] == 1 and report["assessed_trials"] == 0


def test_only_plan_can_waive_preview_and_approval():
    plan = [_plan(require_preview=False, require_approval=False)]
    rows = [_row(preview_action=None, decision_status="NOT_REQUIRED", elapsed_ms=0)]
    report = summarize_action_completion(plan, rows, repetitions=1)
    assert report["strict_success_rate"] == 1 and report["preview_rate"] == 0
    assert report["completion_ms"]["p95"] == 0
    rows[0]["preview_action"] = "set4"
    assert summarize_action_completion(plan, rows, repetitions=1)["strict_success_rate"] == 0


@pytest.mark.parametrize("key", list(_slot()))
def test_each_binding_dimension_must_match(key):
    value = 1 if key == "repetition_index" else "untrusted_private"
    with pytest.raises(ValueError, match="mismatched") as error:
        _one(**{key: value})
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "change",
    [
        {"ticket_id": _slot()["ticket_id"]},
        {"subject_id": "another"},
        {"workspace_id": "another"},
        {"variant_id": "another"},
        {"expected_action": "set4"},
        {"require_approval": False},
        {"target_state": "value4"},
        {"repetition_index": 0},
    ],
)
def test_invalid_frozen_plan_is_rejected_even_without_observations(change):
    with pytest.raises(ValueError):
        summarize_action_completion([_plan(), _plan(index=1, **change)], [], repetitions=2)


def test_duplicate_result_is_not_a_second_effect_or_a_free_retry():
    with pytest.raises(ValueError, match="duplicate"):
        summarize_action_completion([_plan()], [_row(), _row(revoked=True)], repetitions=1)


@pytest.mark.parametrize("k", [0, True, 2, 1.0])
def test_invalid_k_or_incomplete_plan(k):
    with pytest.raises(ValueError):
        summarize_action_completion([_plan()], [], repetitions=k)


@pytest.mark.parametrize(
    "change",
    [
        {"raw_text": "secret"},
        {"route": "not a code"},
        {"observed_state": ""},
        {"revoked": 0},
        {"user_interactions": True},
        {"elapsed_ms": -1},
        {"elapsed_ms": 1.2},
        {"repetition_index": False},
        {"ticket_id": None},
        {"execution_status": "DONE"},
        {"executed_actions": "set3"},
        {"target_state": "value3"},
    ],
)
def test_invalid_observation_has_no_input_in_public_error(change):
    with pytest.raises(ValueError) as error:
        _one(**change)
    assert str(error.value) == "Invalid action trial fields"
    assert error.value.__context__ is None
