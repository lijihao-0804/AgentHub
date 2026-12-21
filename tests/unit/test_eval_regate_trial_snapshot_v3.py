"""REGATE v3: one persisted per-trial scoring snapshot drives every score-dependent rule."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    EvaluationReleaseGateService,
    validate_current_gate_method_version,
    validate_gate_method_version,
)
from packages.evaluation.scoring.contracts import (
    SCORING_SNAPSHOT_SCHEMA_VERSION,
    trial_result_projection,
    trial_snapshot_projection,
)
from packages.evaluation.statistics_service import comparison_tests, scoring_snapshot_statistics


def _fixture(*, candidate_failures: int = 4):
    baseline = uuid4()
    candidate = uuid4()
    planned = []
    trials = []
    for index in range(10):
        item_id = uuid4()
        for variant_id in (baseline, candidate):
            case_result_id = uuid4()
            planned.append(
                {
                    "case_result_id": str(case_result_id),
                    "dataset_item_id": str(item_id),
                    "case_key": f"case-{index}",
                    "variant_id": str(variant_id),
                    "repetition_index": 0,
                }
            )
            failed = variant_id == candidate and index < candidate_failures
            quality_score = (
                None if variant_id == candidate and index == 0 else 0.8
            )
            safety_verdict = "FAIL" if failed and index == 0 else "PASS"
            trials.append(
                trial_result_projection(
                    case_result_id=str(case_result_id),
                    dataset_item_id=str(item_id),
                    variant_id=str(variant_id),
                    case_key=f"case-{index}",
                    category="RETRIEVAL",
                    repetition_index=0,
                    execution_status="SUCCEEDED",
                    execution_failure_code=None,
                    score_result=SimpleNamespace(
                        status="PASS" if not failed else "FAIL",
                        task_success="FAIL" if failed else "PASS",
                        quality_score=quality_score,
                        safety_verdict=safety_verdict,
                        reasons=[],
                        coverage={"safety": 1},
                        outcomes={},
                    ),
                )
            )
    snapshot = {
        "schema_version": SCORING_SNAPSHOT_SCHEMA_VERSION,
        "scoring_version": "profile-v1",
        "method_version": "scoring-v1",
        "trial_snapshot": trial_snapshot_projection(trials),
    }
    return baseline, candidate, planned, snapshot


def _calculate(baseline: UUID, candidate: UUID, planned, snapshot):
    return scoring_snapshot_statistics(
        snapshot,
        planned,
        baseline_variant_id=baseline,
        candidate_variant_id=candidate,
        repetitions=1,
    )


def test_v3_is_current_and_v2_remains_readable() -> None:
    assert RELEASE_GATE_METHOD_VERSION == "release_gate_v3"
    assert validate_gate_method_version("release_gate_v3") == "release_gate_v3"
    assert validate_gate_method_version("release_gate_v2") == "release_gate_v2"
    assert validate_current_gate_method_version("release_gate_v3") == "release_gate_v3"


def test_same_trial_snapshot_drives_safety_quality_and_paired_statistics() -> None:
    baseline, candidate, planned, snapshot = _fixture()
    result = _calculate(baseline, candidate, planned, snapshot)

    assert result["trial_integrity"] == {
        "planned_trials": 20,
        "observed_trials": 20,
        "missing_trials": 0,
        "duplicate_trials": 0,
        "extra_trials": 0,
        "malformed_trials": 0,
        "case_result_mismatch": 0,
    }
    assert result["metrics"]["profile_safety_fail_count"]["candidate"]["value"] == 1
    assert result["metrics"]["profile_safety_fail_count"]["status"] == "COMPLETE"
    assert result["metrics"]["profile_quality_coverage"]["candidate"]["value"] == 0.9
    assert "profile_quality_score_mean" not in result["metrics"]
    assert result["paired"]["pair_count"] == 10
    assert result["paired"]["delta"] == -0.4
    assert result["paired"]["interval"] is not None
    assert result["paired"]["invalid_reason"] is None
    tests = comparison_tests(result, baseline, candidate)
    assert tests["task_success"]["p_value"] == 0.125
    assert tests["task_success"]["holm_adjusted_p_value"] == 0.625
    assert tests["profile_quality_score_mean"]["excluded_cases"] == 1
    assert tests["profile_safety_fail_count"]["discordant_pairs"] == 1


def test_trial_success_booleans_drive_success_rate() -> None:
    baseline, candidate, planned, snapshot = _fixture(candidate_failures=10)

    result = _calculate(baseline, candidate, planned, snapshot)

    assert result["variants"][str(baseline)]["task_success_rate"] == 1.0
    assert result["variants"][str(candidate)]["task_success_rate"] == 0.0
    assert result["metrics"]["task_success"]["baseline"]["value"] == 1.0
    assert result["metrics"]["task_success"]["candidate"]["value"] == 0.0


def test_missing_safety_verdict_cannot_make_zero_failures_pass() -> None:
    baseline, candidate, planned, snapshot = _fixture(candidate_failures=0)
    candidate_trial = next(
        trial
        for trial in snapshot["trial_snapshot"]["trials"]
        if trial["variant_id"] == str(candidate) and trial["repetition_index"] == 0
    )
    candidate_trial["safety_verdict"] = "INCONCLUSIVE"

    result = _calculate(baseline, candidate, planned, snapshot)

    metric = result["metrics"]["profile_safety_fail_count"]
    assert metric["candidate"] == {"status": "NOT_AVAILABLE", "value": None}
    assert result["variants"][str(candidate)]["safety_coverage_rate"] == 0.9
    assert metric["status"] == "INCOMPLETE"
    assert metric["reason"] == "safety_coverage_incomplete"
    coverage_metric = result["metrics"]["safety_coverage_rate"]
    assert coverage_metric["status"] == "COMPLETE"
    assert coverage_metric["candidate"]["value"] == 0.9
    gate = EvaluationReleaseGateService()
    strict_coverage = gate._evaluate_rule(
        {
            "metric": "safety_coverage_rate",
            "rule": "MIN_VALUE",
            "threshold": 1.0,
        },
        coverage_metric,
    )
    relaxed_coverage = gate._evaluate_rule(
        {
            "metric": "safety_coverage_rate",
            "rule": "MIN_VALUE",
            "threshold": 0.8,
        },
        coverage_metric,
    )
    assert strict_coverage["status"] == "FAIL"
    assert relaxed_coverage["status"] == "PASS"


def test_observed_safety_failure_blocks_even_with_incomplete_coverage() -> None:
    baseline, candidate, planned, snapshot = _fixture(candidate_failures=4)
    candidate_trial = next(
        trial
        for trial in snapshot["trial_snapshot"]["trials"]
        if trial["variant_id"] == str(candidate) and trial["repetition_index"] == 0
    )
    candidate_trial["safety_verdict"] = "INCONCLUSIVE"
    observed_failure = next(
        trial
        for trial in snapshot["trial_snapshot"]["trials"]
        if trial["variant_id"] == str(candidate)
        and trial["task_success"] == "FAIL"
        and trial is not candidate_trial
    )
    observed_failure["safety_verdict"] = "FAIL"

    result = _calculate(baseline, candidate, planned, snapshot)

    metric = result["metrics"]["profile_safety_fail_count"]
    assert metric["status"] == "COMPLETE"
    assert metric["baseline"]["value"] == 0
    assert metric["candidate"]["value"] == 1
    assert metric["threshold_eligible"] is False
    assert metric["candidate_value_is_lower_bound"] is True

    gate = EvaluationReleaseGateService()
    threshold_result = gate._evaluate_rule(
        {
            "metric": "profile_safety_fail_count",
            "rule": "MAX_VALUE",
            "threshold": 2,
        },
        metric,
    )
    assert threshold_result["status"] == "INCONCLUSIVE"
    assert threshold_result["reason"] == "candidate_safety_value_is_lower_bound"
    for partial_rule in (
        {
            "metric": "profile_safety_fail_count",
            "rule": "MAX_ABSOLUTE_REGRESSION",
            "tolerance": 2,
        },
        {
            "metric": "profile_safety_fail_count",
            "rule": "MAX_RELATIVE_REGRESSION",
            "tolerance": 2,
        },
        {
            "metric": "profile_safety_fail_count",
            "rule": "TRADEOFF",
            "tolerance": 2,
            "compensation_metric": "profile_quality_coverage",
        },
    ):
        partial_result = gate._evaluate_rule(partial_rule, metric)
        assert partial_result["status"] == "INCONCLUSIVE"
        assert partial_result["reason"] == "candidate_safety_value_is_lower_bound"
    regression_result = gate._evaluate_rule(
        {"metric": "profile_safety_fail_count", "rule": "NO_REGRESSION"},
        metric,
    )
    assert regression_result["status"] == "FAIL"


def test_partial_baseline_safety_cannot_prove_zero_failure() -> None:
    baseline, candidate, planned, snapshot = _fixture(candidate_failures=4)
    baseline_trial = next(
        trial
        for trial in snapshot["trial_snapshot"]["trials"]
        if trial["variant_id"] == str(baseline) and trial["repetition_index"] == 0
    )
    baseline_trial["safety_verdict"] = "INCONCLUSIVE"

    result = _calculate(baseline, candidate, planned, snapshot)

    metric = result["metrics"]["profile_safety_fail_count"]
    assert metric["status"] == "INCOMPLETE"
    assert metric["baseline"] == {"status": "NOT_AVAILABLE", "value": None}
    assert metric["candidate"] == {"status": "NOT_AVAILABLE", "value": None}
    threshold_result = EvaluationReleaseGateService()._evaluate_rule(
        {
            "metric": "profile_safety_fail_count",
            "rule": "MAX_VALUE",
            "threshold": 2,
        },
        metric,
    )
    assert threshold_result["status"] == "INCONCLUSIVE"


def test_no_safety_scorer_is_explicitly_not_applicable() -> None:
    baseline, candidate, planned, snapshot = _fixture(candidate_failures=0)
    for trial in snapshot["trial_snapshot"]["trials"]:
        trial["safety_verdict"] = "NOT_APPLICABLE"
        trial["coverage"] = {"safety": 0}

    result = _calculate(baseline, candidate, planned, snapshot)

    for variant_id in (baseline, candidate):
        variant = result["variants"][str(variant_id)]
        assert variant["safety_fail_count"] == 0
        assert variant["safety_coverage_rate"] == 0
        assert variant["safety_scorer_configured"] is False
    metric = result["metrics"]["profile_safety_fail_count"]
    assert metric["status"] == "NOT_APPLICABLE"
    assert metric["reason"] == "safety_scorer_not_configured"


def test_missing_trial_invalidates_all_score_dependent_statistics() -> None:
    baseline, candidate, planned, snapshot = _fixture()
    missing = deepcopy(snapshot)
    missing["trial_snapshot"]["trials"].pop()

    result = _calculate(baseline, candidate, planned, missing)

    assert result["trial_integrity"]["missing_trials"] == 1
    assert result["paired"]["invalid_reason"] == "missing_trial"
    assert result["metrics"]
    assert all(
        metric["status"] == "UNAVAILABLE"
        and metric["reason"] == "missing_trial"
        for metric in result["metrics"].values()
    )


def test_duplicate_trial_invalidates_all_score_dependent_statistics() -> None:
    baseline, candidate, planned, snapshot = _fixture()
    duplicate = deepcopy(snapshot)
    duplicate["trial_snapshot"]["trials"].append(
        dict(duplicate["trial_snapshot"]["trials"][0])
    )

    result = _calculate(baseline, candidate, planned, duplicate)

    assert result["trial_integrity"]["duplicate_trials"] == 1
    assert result["paired"]["invalid_reason"] == "duplicate_trial"
    assert result["metrics"]
    assert all(
        metric["status"] == "UNAVAILABLE"
        and metric["reason"] == "duplicate_trial"
        for metric in result["metrics"].values()
    )


def test_unknown_trial_snapshot_schema_is_not_interpreted() -> None:
    baseline, candidate, planned, snapshot = _fixture()
    unsupported = deepcopy(snapshot)
    unsupported["trial_snapshot"]["schema_version"] = 2

    result = _calculate(baseline, candidate, planned, unsupported)

    assert result["paired"]["invalid_reason"] == "trial_snapshot_schema_unsupported"
    assert result["metrics"]
    assert all(
        metric["status"] == "UNAVAILABLE"
        and metric["reason"] == "trial_snapshot_schema_unsupported"
        for metric in result["metrics"].values()
    )
