from copy import deepcopy

import pytest

from packages.evaluation.metrics import MetricDirection, compare_metric_values
from packages.evaluation.metrics_service import (
    _metric_from_row,
    _metric_mismatch,
    _not_comparable_metric,
)
from packages.evaluation.models import EvaluationExperimentComparison, EvaluationMetricResult
from packages.evaluation.release_gate import EvaluationReleaseGateService

COST = "cost_per_successful_execution"


def _cost(value, currency="USD", version="v1"):
    return EvaluationMetricResult(
        metric_name=COST,
        status="AVAILABLE",
        value=value,
        sample_count=1,
        details={"currency": currency},
        evaluator_version=version,
    )


@pytest.mark.parametrize("rule", ["MIN_VALUE", "MAX_VALUE", "NO_REGRESSION"])
@pytest.mark.parametrize(
    "currency,version,reason",
    [("CNY", "v1", "currency_mismatch"), ("USD", "v2", "evaluator_version_mismatch")],
)
def test_mismatch_blocks_current_and_historical_metrics(rule, currency, version, reason):
    before, after = _cost(0.8), _cost(0.9, currency, version)
    mismatch = _metric_mismatch(before, after)
    assert mismatch == reason
    metric = _not_comparable_metric(_metric_from_row(before), _metric_from_row(after), mismatch)
    assert metric["threshold_eligible"] is False
    gate = EvaluationReleaseGateService()
    item = {"metric": COST, "rule": rule}
    if rule != "NO_REGRESSION":
        item["threshold"] = 0.9
    policy = gate._validate_policy({"rules": [item]})
    comparison = EvaluationExperimentComparison(
        status="COMPLETE" if version == "v1" else "NOT_COMPARABLE", metrics={COST: metric}
    )
    for historical in (False, True):
        if historical:
            del metric["threshold_eligible"]
        original = deepcopy(metric)
        assert gate._evaluate_rule(item, metric)["reason"] == reason
        status, results, reasons = gate._evaluate(comparison, policy)
        assert status == results[0]["status"] == "INCONCLUSIVE"
        assert results[0]["reason"] == reason
        assert f"{COST}:INCONCLUSIVE" in reasons
        assert comparison.metrics[COST] == original


@pytest.mark.parametrize(
    "rule,threshold,expected",
    [
        ("MIN_VALUE", 0.9, "PASS"),
        ("MAX_VALUE", 0.9, "PASS"),
        ("MIN_VALUE", 0.91, "FAIL"),
        ("MAX_VALUE", 0.89, "FAIL"),
    ],
)
def test_unpaired_aggregate_can_prove_only_eligible_absolute_thresholds(rule, threshold, expected):
    metric = compare_metric_values(
        _metric_from_row(_cost(0.8)),
        _metric_from_row(_cost(0.9)),
        direction=MetricDirection.LOWER_IS_BETTER,
    ).to_dict()
    assert metric["reason"] == "no_applicable_pairs"
    comparison = EvaluationExperimentComparison(status="COMPLETE", metrics={COST: metric})
    gate = EvaluationReleaseGateService()
    item = {"metric": COST, "rule": rule, "threshold": threshold}
    policy = gate._validate_policy({"rules": [item]})
    assert gate._evaluate(comparison, policy)[0] == expected
    metric["threshold_eligible"] = False
    assert gate._evaluate(comparison, policy)[0] == "INCONCLUSIVE"


@pytest.mark.parametrize(
    "status,reason",
    [
        ("COMPLETE", "currency_mismatch"),
        ("NOT_COMPARABLE", "evaluator_version_mismatch"),
    ],
)
def test_independent_safety_failure_takes_priority(status, reason):
    comparison = EvaluationExperimentComparison(
        status=status,
        metrics={
            COST: {"status": "NOT_COMPARABLE", "reason": reason},
            "task_success": {
                "status": "COMPLETE",
                "direction": "HIGHER_IS_BETTER",
                "baseline": {"status": "AVAILABLE", "value": 1},
                "candidate": {"status": "AVAILABLE", "value": 0},
            },
        },
    )
    gate = EvaluationReleaseGateService()
    policy = gate._validate_policy(
        {
            "rules": [
                {"metric": COST, "rule": "MAX_VALUE", "threshold": 1},
                {"metric": "task_success", "rule": "NO_REGRESSION", "safety": True},
            ]
        }
    )
    decision, results, reasons = gate._evaluate(comparison, policy)
    assert decision == "FAIL"
    assert results[0]["reason"] == reason
    assert "task_success:FAIL" in reasons
