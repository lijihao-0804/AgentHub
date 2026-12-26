"""Synthetic task rows only. No dataset or provider is required."""

import json
from copy import deepcopy

import pytest

from scripts.ctx43_report import describe


def _row(**changes):
    return {
        "strategy": "recent",
        "window": 1000,
        "passed": True,
        "complete": True,
        "required_kept": 1,
        "required_total": 1,
        "forbidden": False,
        "should_refuse": False,
        "refused": False,
        "attempts": 0,
        "violations": 0,
        "before": 100,
        "estimated": 80,
        "input_tokens": 90,
        "output_tokens": 10,
        "cost_cny": 0.1,
        "first_ms": 10,
        "elapsed_ms": 100,
        **changes,
    }


def test_grouping_is_stable_and_excludes_unrelated_fields():
    assert describe([]) == []
    rows = [
        _row(window=2000, notes="private"),
        _row(strategy="mask"),
        _row(passed=False),
        _row(),
    ]
    original = deepcopy(rows)
    report = describe(rows)
    assert rows == original
    assert describe(rows[::-1]) == report
    assert [(r["strategy"], r["window"], r["n"], r["passed"]) for r in report] == [
        ("mask", 1000, 1, 1),
        ("recent", 1000, 2, 1),
        ("recent", 2000, 1, 1),
    ]
    assert "private" not in json.dumps(report, allow_nan=False)


def test_weighted_rates_failure_cost_and_interpolated_percentiles():
    failure = _row(
        passed=False,
        complete=False,
        required_kept=1,
        required_total=3,
        forbidden=True,
        attempts=3,
        violations=2,
        before=300,
        estimated=120,
        input_tokens=210,
        output_tokens=0,
        cost_cny=0.2,
        first_ms=30,
        elapsed_ms=300,
    )
    (r,) = describe([_row(), failure])
    assert r["pass_rate"] == r["complete_rate"] == r["forbidden_rate"] == 0.5
    assert (r["required_kept"], r["required_total"], r["required_rate"]) == (2, 4, 0.5)
    assert (r["attempts"], r["violations"]) == (3, 2)
    assert (r["estimated"], r["before"], r["compression_ratio"]) == (200, 400, 0.5)
    assert (r["input_tokens"], r["output_tokens"]) == (300, 10)
    assert r["cost_cny"] == r["cost_per_success_cny"] == 0.3
    assert (r["first_p50_ms"], r["first_p95_ms"]) == (20, 29)
    assert (r["elapsed_p50_ms"], r["elapsed_p95_ms"]) == (200, 290)
    assert set(r["coverage"].values()) == {1}


def test_refusal_denominator_and_all_costs_per_success():
    (r,) = describe(
        [
            _row(should_refuse=True, refused=True, correct_refusal=True),
            _row(should_refuse=True, passed=False, correct_refusal=False),
            _row(refused=True, passed=False),
            _row(),
        ]
    )
    assert (r["should_refuse"], r["correct_refusals"], r["refusal_rate"]) == (2, 1, 0.5)
    assert r["cost_per_success_cny"] == 0.2


def test_wrong_refusal_action_does_not_count_as_correct():
    (r,) = describe(
        [
            _row(should_refuse=True, refused=True, correct_refusal=False, passed=False),
            # Exact action but insufficient references.
            _row(should_refuse=True, refused=True, correct_refusal=True, passed=False),
            _row(),
        ]
    )
    assert r["overall_refusal_rate"] == 2 / 3
    assert (r["refused_when_required"], r["refusal_rate"]) == (2, 1)
    assert (r["correct_refusals"], r["correct_refusal_rate"]) == (1, 0.5)
    assert r["correct_refusal_coverage"] == 1
    assert r["passed"] == 1


def test_legacy_refusals_cannot_imply_action_correctness():
    (r,) = describe(
        [
            _row(should_refuse=True, refused=True),
            _row(should_refuse=True, refused=True, correct_refusal=True),
        ]
    )
    assert r["refusal_rate"] == 1
    assert r["correct_refusal_coverage"] == 0.5
    assert r["correct_refusals"] is r["correct_refusal_rate"] is None
    assert r["summary_attempts"] is r["fallback_counts"] is r["fallback_pass_rate"] is None
    assert r["summary_attempts_coverage"] == r["fallback_coverage"] == 0


def _trial(stages, reason, passed=True):
    return _row(
        strategy="hybrid",
        usage=[{"stage": stage} for stage in stages],
        record={"compression": {"fallback": reason}},
        passed=passed,
    )


def test_summary_calls_fallback_reasons_and_final_task_success_are_independent():
    (r,) = describe(
        [
            _trial(["summary", "answer"], "invalid"),
            _trial(["summary", "answer"], "timeout", False),
            _trial(["answer"], "budget"),
            _trial(["summary", "answer"], "invalid", False),
            _trial(["summary", "answer"], None),
            _trial(["answer"], None),
            _trial(["summary", "answer"], None),
        ]
    )
    assert (r["n"], r["passed"], r["summary_attempts"]) == (7, 5, 5)
    assert r["fallback_counts"] == {"invalid": 2, "timeout": 1, "budget": 1}
    assert (r["fallback_total"], r["fallback_passed"], r["fallback_pass_rate"]) == (4, 2, 0.5)
    assert r["summary_attempts_coverage"] == r["fallback_coverage"] == 1
    (clean,) = describe([_trial(["answer"], None)])
    assert clean["summary_attempts"] == clean["fallback_total"] == 0
    assert clean["fallback_counts"] == {} and clean["fallback_pass_rate"] is None


def test_missing_stage_or_fallback_does_not_silently_count_as_clean():
    good = _trial(["summary", "answer"], "invalid")
    (r,) = describe([good, {**good, "record": {"compression": {}}}])
    assert r["summary_attempts"] == 2 and r["fallback_coverage"] == 0.5
    assert r["fallback_counts"] is r["fallback_total"] is r["fallback_pass_rate"] is None
    (r,) = describe([good, {**good, "usage": [{}]}])
    assert r["summary_attempts"] is None and r["summary_attempts_coverage"] == 0.5
    assert r["fallback_counts"] == {"invalid": 2} and r["fallback_pass_rate"] == 1


def test_partial_coverage_is_independent_and_zero_is_observed():
    (r,) = describe(
        [
            _row(first_ms=0, elapsed_ms=None, input_tokens=0, cost_cny=0),
            _row(passed=False, first_ms=None, input_tokens=None, cost_cny=None),
        ]
    )
    assert r["coverage"] == {
        "first_ms": 0.5,
        "elapsed_ms": 0.5,
        "input_tokens": 0.5,
        "output_tokens": 1,
        "cost_cny": 0.5,
    }
    assert r["input_tokens"] is r["cost_cny"] is r["cost_per_success_cny"] is None
    assert r["known_input_tokens"] == r["known_cost_cny"] == 0
    assert r["output_tokens"] == 20
    assert r["first_p50_ms"] == r["first_p95_ms"] == 0
    assert r["elapsed_p50_ms"] == r["elapsed_p95_ms"] == 100


def test_no_observations_and_undefined_denominators():
    (r,) = describe(
        [
            _row(
                required_kept=0,
                required_total=0,
                before=0,
                estimated=0,
                first_ms=None,
                elapsed_ms=None,
                input_tokens=None,
                output_tokens=None,
                cost_cny=None,
            )
        ]
    )
    assert set(r["coverage"].values()) == {0}
    assert r["required_rate"] is r["refusal_rate"] is r["compression_ratio"] is None
    assert r["known_input_tokens"] is r["known_output_tokens"] is r["known_cost_cny"] is None
    assert r["first_p50_ms"] is r["first_p95_ms"] is None
    assert r["elapsed_p50_ms"] is r["elapsed_p95_ms"] is None
    (failed,) = describe([_row(passed=False)])
    assert failed["cost_cny"] == 0.1
    assert failed["cost_per_success_cny"] is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"required_kept": 2},
        {"passed": 1},
        {"correct_refusal": 1},
        {"correct_refusal": True},
        {"input_tokens": False},
        {"violations": -1},
        {"first_ms": 101},
        {"elapsed_ms": float("inf")},
        {"cost_cny": float("nan")},
    ],
)
def test_invalid_counts_and_measurements_are_rejected(invalid):
    with pytest.raises(ValueError):
        describe([_row(**invalid)])
