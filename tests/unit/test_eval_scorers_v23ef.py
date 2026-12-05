"""V2-3e/f: deterministic scorers."""

from __future__ import annotations

import pytest

from packages.evaluation.scoring.scorers import (
    artifact_check,
    business_postcondition,
    execution_ok,
    structured_assertion,
    tool_contract,
    trajectory_constraint,
)


def test_structured_assertion_whitelist() -> None:
    values = {"result": {"count": 3, "tags": ["a", "b"]}}
    results = structured_assertion(
        values,
        [
            {"id": "c", "path": "result.count", "op": "GTE", "value": 2},
            {"id": "tag", "path": "result.tags", "op": "CONTAINS", "value": "a"},
            {"id": "cnt", "path": "result.tags", "op": "COUNT_EQ", "value": 2},
            {"id": "missing", "path": "result.none", "op": "EXISTS"},
        ],
    )
    assert [r["ok"] for r in results] == [True, True, True, False]
    with pytest.raises(ValueError):
        structured_assertion(values, [{"op": "EVAL_PYTHON", "value": "1"}])  # not allowed


def test_business_postcondition_independent_state() -> None:
    assert (
        business_postcondition({"ticket": {"status": "OPEN"}}, {"ticket.status": "OPEN"})["status"]
        == "PASS"
    )
    fail = business_postcondition({"ticket": {"status": "CLOSED"}}, {"ticket.status": "OPEN"})
    assert fail["status"] == "FAIL" and fail["mismatches"]
    assert business_postcondition(None, {"x": 1})["status"] == "UNKNOWN"


def test_artifact_check() -> None:
    ok = artifact_check({"hash": "h", "size": 10}, {"hash": "h", "min_size": 5})
    assert ok["status"] == "PASS"
    assert artifact_check(None, {"required": True})["status"] == "FAIL"
    assert artifact_check({"hash": "h"}, {"hash": "x"})["reason"] == "artifact_hash_mismatch"


def test_tool_contract() -> None:
    contract = tool_contract(
        {"tool_identity": "create_ticket", "arguments": {"a": 1}},
        {
            "proposed_identity": "create_ticket",
            "executed_identity": "create_ticket",
            "arguments": {"a": 1},
            "execution_status": "SUCCEEDED",
        },
    )
    assert contract == {
        "tool_selection_ok": True,
        "tool_arguments_ok": True,
        "tool_dispatch_observed": True,
        "tool_execution_succeeded": True,
    }


def test_tool_identity_without_execution_is_not_success() -> None:
    contract = tool_contract(
        {"tool_identity": "create_ticket", "arguments": {}},
        {"proposed_identity": "create_ticket", "executed_identity": "create_ticket"},
    )
    assert contract["tool_execution_succeeded"] is False
    assert execution_ok("create_ticket") is False


def test_trajectory_constraint_returns_trajectory_metrics() -> None:
    result = trajectory_constraint(
        {"trajectory": {"required_tools": ["a"], "postcondition": {"done": True}}},
        {"steps": ["a"], "business_outcome": {"done": True}},
    )
    assert result["tool_trajectory_required_coverage"].value == 1
    assert result["task_success"].value == 1


def test_tool_contract_reads_real_trajectory_fields() -> None:
    from packages.core.canonical.json_hash import canonical_json_hash

    observation = {
        "steps": [
            {
                "tool_identities": ["calculator"],
                "arguments_hashes": [canonical_json_hash({"x": 1})],
                "tool_results": [{"status": "SUCCEEDED"}],
            }
        ]
    }
    result = tool_contract({"tool_identity": "calculator", "arguments": {"x": 1}}, observation)
    assert all(result.values())


def test_fact_verification_and_numeric_use_projected_values() -> None:
    from types import SimpleNamespace

    from packages.evaluation.scoring.case_profile import evaluate_profile_case

    fact = evaluate_profile_case(
        SimpleNamespace(category="FACT_VERIFICATION", expected={"label": "SUPPORTED"}),
        {"fact_label": "SUPPORTED"},
        {"scorers": [{"id": "f", "type": "FACT_VERIFICATION", "role": "REQUIRED"}]},
    )
    assert fact.status == "PASS"
    numeric = evaluate_profile_case(
        SimpleNamespace(category="KNOWLEDGE_QA", expected={"value": 5}),
        {"numeric_value": 5.0},
        {"scorers": [{"id": "n", "type": "NUMERIC_TOLERANCE", "role": "REQUIRED"}]},
    )
    assert numeric.status == "PASS"
