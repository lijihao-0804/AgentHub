"""Review 27. Fresh gate decisions with historical and complete projections."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.evaluation.metrics import (
    MetricDirection,
    MetricStatus,
    MetricValue,
    compare_metric_values,
)
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.statistics_service import _matched_success
from tests.unit.test_eval_regate_trial_snapshot_v3 import _calculate, _fixture


def _paired(before, after, n=100):
    base, candidate = uuid4(), uuid4()
    trials = {
        f"case-{i}": {j: {base: before, candidate: after} for j in range(2)} for i in range(n)
    }
    return _matched_success(trials, base, candidate)


def _bound(paired, threshold=0.05, rule="NON_INFERIORITY"):
    return EvaluationReleaseGateService()._evaluate_paired_interval(
        {"metric": "success_rate_delta", "rule": rule, "threshold": threshold}, {"paired": paired}
    )


@pytest.mark.parametrize(
    "before,after,margin,status",
    [(1, 0, 0.05, "FAIL"), (0, 1, 0, "PASS"), (1, 1, 0.05, "PASS"), (1, 1, 0, "INCONCLUSIVE")],
)
def test_constant_case_delta_uses_conservative_bounds(before, after, margin, status):
    paired = _paired(before, after)
    original = deepcopy(paired)
    result = _bound(paired, margin)
    assert paired == original
    assert result["status"] == status
    assert result["pair_count"] == 100
    assert result["ci_lower"] < result["ci_upper"]
    assert result["ci_lower"] == pytest.approx((1 + after - before) * (0.025**0.01) - 1)
    assert result["interval_method"] == "bounded_case_extrema_95_v1"
    assert _bound(paired, -margin, "MIN_CI_LOWER_BOUND")["status"] == status


def test_constant_projection_needs_verified_distinct_cases_and_full_coverage():
    complete = _paired(0, 1)
    for change in (
        {"case_key": "case-1"},
        {"delta": -1},
        {"matched_repetitions": 1},
        {"baseline_missing": 1},
        {"candidate_missing": 1},
    ):
        paired = deepcopy(complete)
        paired["cases"][0].update(change)
        assert _bound(paired)["status"] == "INCONCLUSIVE"
    for change in (
        {"cases": []},
        {"method_version": "historical"},
        {"planned_repetitions": 99},
        {"missing_repetitions": 1},
        {"delta": 0.99},
    ):
        assert _bound(complete | change)["status"] == "INCONCLUSIVE"
    assert _bound(_paired(0, 1, n=9))["reason"] == "insufficient_pairs"


def _metric(before, after, direction):
    return compare_metric_values(
        MetricValue("metric", MetricStatus.AVAILABLE, before, 20),
        MetricValue("metric", MetricStatus.AVAILABLE, after, 20),
        direction=direction,
        paired=[(before, after)] * 20,
    ).to_dict()


def test_zero_baseline_in_verified_rescore_uses_bound_pairs_without_mutating_snapshot():
    base, candidate, plan, snapshot = _fixture(candidate_failures=2)
    for trial in snapshot["trial_snapshot"]["trials"]:
        if trial["variant_id"] == str(base):
            trial["task_success"] = "FAIL"
    stats = _calculate(base, candidate, plan, snapshot)
    original = deepcopy(stats)
    comparison = SimpleNamespace(
        status="COMPLETE", baseline_variant_id=base, candidate_variant_id=candidate, metrics={}
    )
    policy = {
        "rules": [{"metric": "task_success", "rule": "MAX_RELATIVE_REGRESSION", "tolerance": 0}]
    }
    status, rows, _ = EvaluationReleaseGateService()._evaluate(
        comparison, policy, statistics=stats, metrics_override=stats["metrics"]
    )
    assert status == "PASS"
    assert rows[0]["baseline"] == 0 and rows[0]["candidate"] == 0.8
    assert stats == original


@pytest.mark.parametrize(
    "direction,after,status",
    [
        (MetricDirection.HIGHER_IS_BETTER, 0.8, "PASS"),
        (MetricDirection.LOWER_IS_BETTER, 5, "FAIL"),
        (MetricDirection.HIGHER_IS_BETTER, -0.1, "FAIL"),
        (MetricDirection.LOWER_IS_BETTER, 0, "PASS"),
    ],
)
@pytest.mark.parametrize("kind", ["MAX_RELATIVE_REGRESSION", "TRADEOFF"])
def test_relative_threshold_at_zero_is_directional_without_a_fake_ratio(
    direction, after, status, kind
):
    metric = _metric(0, after, direction)
    result = EvaluationReleaseGateService()._evaluate_rule(
        {"metric": "metric", "rule": kind, "tolerance": 100}, metric
    )
    assert result["status"] == status
    assert result["baseline"] == 0 and result["candidate"] == after
    assert metric["relative_delta"] is None


@pytest.mark.parametrize("kind,status", [("MIN_VALUE", "PASS"), ("MAX_VALUE", "FAIL")])
def test_absolute_threshold_only_needs_eligible_candidate(kind, status):
    gate = EvaluationReleaseGateService()
    rule = {"metric": "latency_p95_ms", "rule": kind, "threshold": 2}
    metric = {
        "baseline": {"status": "NOT_AVAILABLE", "value": None},
        "candidate": {"status": "AVAILABLE", "value": 3},
    }
    assert gate._evaluate_rule(rule, metric)["status"] == status
    assert gate._evaluate_rule(rule, metric | {"baseline": None})["status"] == status
    for change in (
        {"threshold_eligible": False},
        {"candidate_value_is_lower_bound": True},
        {"reason": "currency_mismatch"},
        {"candidate": {"status": "NOT_AVAILABLE"}},
    ):
        assert gate._evaluate_rule(rule, metric | change)["status"] == "INCONCLUSIVE"


def test_tradeoff_cannot_compensate_with_incomplete_observations():
    gate = EvaluationReleaseGateService()
    rule = {
        "metric": "cost",
        "rule": "TRADEOFF",
        "tolerance": 0.1,
        "compensation_metric": "task_success",
        "min_compensation_gain": 0.1,
    }
    primary = _metric(0, 5, MetricDirection.LOWER_IS_BETTER)
    gain = _metric(0.1, 0.8, MetricDirection.HIGHER_IS_BETTER)
    assert gate._evaluate_tradeoff(rule, primary, gain)["status"] == "PASS"
    for change in (
        {"threshold_eligible": False},
        {"missing_pairs": 1},
        {"candidate_value_is_lower_bound": True},
    ):
        checked = gate._evaluate_tradeoff(rule, primary, gain | change)
        assert checked["status"] == checked["compensation"]["status"] == "INCONCLUSIVE"
