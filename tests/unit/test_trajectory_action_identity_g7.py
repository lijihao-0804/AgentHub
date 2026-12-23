"""Synthetic execution evidence only. No database, provider or tool dispatch."""

import pytest

from packages.evaluation.trajectory import build_trajectory_observation


def _step(logical_id=None, *, kind="ACTION", status="SUCCEEDED"):
    return {
        "kind": kind,
        "status": status,
        "tool_identities": ["synthetic_write"],
        "arguments_hashes": ["a" * 64],
        "logical_action_ids": [logical_id] if logical_id else [],
    }


def _approval(logical_id, status):
    return {
        "logical_action_id": logical_id,
        "decision_status": "APPROVED",
        "execution_status": status,
        "tool_identity": "synthetic_write",
        "arguments_hash": "a" * 64,
    }


@pytest.mark.parametrize("terminal,valid", [("NEEDS_ATTENTION", True), ("SUCCEEDED", False)])
@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_actions_with_equal_arguments_keep_unknown_outcome(terminal, valid, reverse):
    approvals = [_approval("first", "SUCCEEDED"), _approval("second", "UNKNOWN_OUTCOME")]
    result = build_trajectory_observation(
        steps=[_step("first")],
        approvals=approvals[::-1] if reverse else approvals,
        terminal={"status": terminal},
    )
    for key in ("action_calls", "executed_calls", "tool_calls"):
        assert [(c["logical_action_id"], c["status"]) for c in result[key]] == [
            ("first", "SUCCEEDED"),
            ("second", "UNKNOWN_OUTCOME"),
        ]
    assert result["unknown_outcome_semantics_ok"] is valid
    assert not result["duplicate_side_effect"]
    assert not result["unauthorized_execution"]
    assert sum(row["kind"] == "ACTION" for row in result["execution_evidence"]) == 2


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED"])
def test_matching_arguments_do_not_hide_other_terminal_actions(status):
    result = build_trajectory_observation(
        steps=[_step("first")],
        approvals=[_approval("first", "SUCCEEDED"), _approval("second", status)],
    )
    assert [c["logical_action_id"] for c in result["executed_calls"]] == ["first", "second"]


@pytest.mark.parametrize("kind", ["ACTION", "TOOL_EXECUTE"])
def test_legacy_step_matches_only_one_compatible_approval(kind):
    historical = _step(kind=kind)
    first = _approval("first", "SUCCEEDED")
    result = build_trajectory_observation(steps=[historical], approvals=[first])
    assert len(result["executed_calls"]) == 1
    assert not result["executed_calls"][0].get("logical_action_id")
    result = build_trajectory_observation(
        steps=[historical],
        approvals=[_approval("second", "UNKNOWN_OUTCOME"), first, _approval("third", "SUCCEEDED")],
    )
    assert len(result["executed_calls"]) == 3
    assert {c.get("logical_action_id") for c in result["executed_calls"]} == {
        None,
        "second",
        "third",
    }
    assert not result["unknown_outcome_semantics_ok"]


@pytest.mark.parametrize(
    "step_status,approval_status,expected_count",
    [
        ("SUCCESS", "SUCCEEDED", 1),
        ("UNKNOWN_OUTCOME", "UNKNOWN_OUTCOME", 1),
        (None, "SUCCEEDED", 1),
        (None, "UNKNOWN_OUTCOME", 2),
        ("FAILED", "UNKNOWN_OUTCOME", 2),
    ],
)
def test_legacy_status_compatibility(step_status, approval_status, expected_count):
    step = _step(status=step_status)
    if step_status is None:
        del step["status"]
    result = build_trajectory_observation(
        steps=[step],
        approvals=[_approval("one", approval_status)],
        terminal={"status": "SUCCEEDED"},
    )
    assert len(result["executed_calls"]) == expected_count
    assert result["unknown_outcome_semantics_ok"] is (approval_status != "UNKNOWN_OUTCOME")


def test_approval_replay_is_not_a_second_execution_but_repeated_steps_are_visible():
    fact = _approval("one", "SUCCEEDED")
    result = build_trajectory_observation(steps=[], approvals=[fact, dict(fact)])
    assert len(result["action_calls"]) == 1
    assert not result["duplicate_side_effect"]
    result = build_trajectory_observation(steps=[_step("one"), _step("one")], approvals=[fact])
    assert len(result["action_calls"]) == 2
    assert result["duplicate_side_effect"]


def test_unidentified_or_pending_approval_does_not_invent_execution():
    result = build_trajectory_observation(
        steps=[], approvals=[_approval(None, "SUCCEEDED"), _approval("pending", "NOT_STARTED")]
    )
    assert not result["executed_calls"]
