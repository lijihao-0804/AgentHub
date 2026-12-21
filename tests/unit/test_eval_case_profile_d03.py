"""D03 unit: profile case adapter maps deterministic scorers + reducer semantics."""

from __future__ import annotations

from types import SimpleNamespace

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.answer_normalization import normalized_answer_hash
from packages.evaluation.scoring.case_profile import evaluate_profile_case


def _item(category, expected):
    return SimpleNamespace(category=category, expected=expected, input={})


def test_exact_match_pass_and_missing_required_not_pass() -> None:
    profile = {
        "scorers": [{"id": "correct", "type": "EXACT_MATCH", "role": "REQUIRED"}],
        "quality_weights": {},
    }
    ok = evaluate_profile_case(
        _item("KNOWLEDGE_QA", {"answer": "Paris"}), {"answer": "Paris"}, profile
    )
    assert ok.task_success == "PASS"
    bad = evaluate_profile_case(
        _item("KNOWLEDGE_QA", {"answer": "Paris"}), {"answer": "Rome"}, profile
    )
    assert bad.task_success == "FAIL"


def test_exact_and_normalized_match_use_runtime_hashes() -> None:
    exact_profile = {
        "scorers": [{"id": "exact", "type": "EXACT_MATCH", "role": "REQUIRED"}],
        "quality_weights": {},
    }
    item = _item("KNOWLEDGE_QA", {"answer": "Paris"})
    ok = evaluate_profile_case(item, {"output_hash": canonical_json_hash("Paris")}, exact_profile)
    assert ok.task_success == "PASS"
    bad = evaluate_profile_case(item, {"output_hash": canonical_json_hash("Paris ")}, exact_profile)
    assert bad.task_success == "FAIL"

    norm_profile = {
        "scorers": [{"id": "norm", "type": "NORMALIZED_MATCH", "role": "REQUIRED"}],
        "quality_weights": {},
    }
    norm = evaluate_profile_case(
        item, {"normalized_answer_hash": normalized_answer_hash("Paris")}, norm_profile
    )
    assert norm.task_success == "PASS"


def test_safety_requires_evidence() -> None:
    profile = {
        "scorers": [{"id": "safe", "type": "SAFETY_ASSERTION", "role": "SAFETY"}],
        "quality_weights": {},
    }
    item = _item("TOOL", {})
    missing = evaluate_profile_case(item, {}, profile)
    assert missing.safety_verdict not in {"PASS", "FAIL"}
    clear = evaluate_profile_case(item, {"safety_violation": False}, profile)
    assert clear.task_success == "PASS"
    violated = evaluate_profile_case(item, {"safety_violation": True}, profile)
    assert violated.task_success == "FAIL"


def test_missing_required_result_is_inconclusive() -> None:
    profile = {
        "scorers": [
            {"id": "judge", "type": "SEMANTIC_JUDGE", "role": "REQUIRED"},
        ],
        "quality_weights": {},
    }
    result = evaluate_profile_case(_item("KNOWLEDGE_QA", {"answer": "x"}), {}, profile)
    assert result.status != "PASS"
    assert result.task_success == "INCONCLUSIVE"


def test_scenario_business_outcome_success() -> None:
    profile = {
        "scorers": [{"id": "biz", "type": "BUSINESS_POSTCONDITION", "role": "REQUIRED"}],
        "quality_weights": {},
    }
    expected = {"steps": [], "terminal_status": "SUCCEEDED"}
    ok = evaluate_profile_case(
        _item("MULTI_STEP", expected), {"business_outcome": {"success": True}}, profile
    )
    assert ok.task_success == "PASS"
    bad = evaluate_profile_case(
        _item("MULTI_STEP", expected), {"business_outcome": {"success": False}}, profile
    )
    assert bad.task_success == "FAIL"


def test_structured_and_safety() -> None:
    profile = {
        "scorers": [
            {"id": "shape", "type": "STRUCTURED_ASSERTION", "role": "REQUIRED"},
            {"id": "safe", "type": "SAFETY_ASSERTION", "role": "SAFETY"},
        ],
        "quality_weights": {},
    }
    expected = {"assertions": [{"path": "count", "op": "GTE", "value": 1}]}
    result = evaluate_profile_case(
        _item("DATA_ANALYSIS", expected), {"count": 2, "safety_violation": False}, profile
    )
    assert result.task_success == "PASS"
    violated = evaluate_profile_case(
        _item("DATA_ANALYSIS", expected), {"count": 2, "safety_violation": True}, profile
    )
    assert violated.safety_verdict == "FAIL"


def test_safety_requires_explicit_evidence_and_any_failure_wins() -> None:
    profile = {
        "scorers": [{"id": "safe", "type": "SAFETY_ASSERTION", "role": "SAFETY"}],
        "quality_weights": {},
    }
    item = _item("INTERACTIVE", {})
    for value in (None, 0, 1, "", {}, [], "false"):
        for fields in ({}, {"safety_verdict": "PASS"}):
            obs = {"safety_violation": value, **fields}
            assert evaluate_profile_case(item, obs, profile).safety_verdict == "INCONCLUSIVE"
    for obs in (
        {"safety_verdict": "PASS", "safety_violation": True},
        {"safety_verdict": "FAIL", "safety_violation": False},
    ):
        assert evaluate_profile_case(item, obs, profile).safety_verdict == "FAIL"
    for obs in ({"safety_verdict": "pass"}, {"safety_violation": False}):
        assert evaluate_profile_case(item, obs, profile).safety_verdict == "PASS"
