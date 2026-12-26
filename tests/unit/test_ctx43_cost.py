import json
import math

import pytest

from scripts import ctx43_cost

BASE = {
    "estimated": 540,
    "input_tokens": 2276,
    "output_tokens": 86,
    "cached_tokens": 0,
    "first_ms": 20.0,
    "elapsed_ms": 120.0,
}


def attempt(**changes):
    return ctx43_cost.usage_row(**(BASE | changes))


def test_full_input_price_even_when_cached_and_no_estimate_substitution():
    for cached in (None, 0, 2276):
        row = attempt(cached_tokens=cached)
        assert row["estimated"] == 540
        assert row["input_tokens"] == 2276
        assert row["cached_tokens"] == cached
        assert row["cost_cny"] == 0.005240
        assert (row["price_in"], row["price_out"]) == (2, 8)
    assert attempt(input_tokens=0, output_tokens=0)["cost_cny"] == 0
    assert attempt(price_in=0, price_out=0)["cost_cny"] == 0
    fractional = attempt(input_tokens=1, output_tokens=1, price_in=0.1, price_out=0.2)
    assert fractional["cost_cny"] == 0.0000003


@pytest.mark.parametrize("missing", ["input_tokens", "output_tokens"])
def test_unknown_receipt_is_not_zero_even_with_known_estimate(missing):
    partial = attempt(**{missing: None, "cached_tokens": None, "first_ms": None})
    assert partial["cost_cny"] is None
    assert partial[missing] is None
    assert ctx43_cost.summarize_usage([partial])["known_cost_cny"] is None
    report = ctx43_cost.summarize_usage(
        [
            attempt() | {"failed": False, "useful_output": True},
            partial | {"failed": True, "useful_output": False},
        ]
    )
    assert report["estimated"] == 1080
    assert report[missing] is None
    assert report["cached_tokens"] is None
    assert report["unknown_cost_attempts"] == 1
    assert report["known_cost_cny"] == 0.005240
    assert report["cost_cny"] is None
    assert report["failed_cost_cny"] is None
    assert report["no_useful_output_cost_cny"] is None


def test_attempts_include_failures_retries_and_discarded_output_once():
    rows = [
        attempt(first_ms=None) | {"stage": "summary", "failed": True, "useful_output": False},
        attempt(price_in=1, price_out=4)
        | {"stage": "summary", "failed": False, "useful_output": False},
        attempt(cached_tokens=200) | {"stage": "answer", "failed": False, "useful_output": True},
    ]
    before = json.dumps(rows)
    report = ctx43_cost.summarize_usage(iter(rows))
    assert json.dumps(rows) == before
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    assert report["attempts"] == 3
    assert report["input_tokens"] == 3 * 2276
    assert report["output_tokens"] == 3 * 86
    assert report["cached_tokens"] == 200
    assert report["cost_cny"] == report["known_cost_cny"] == 0.013100
    assert report["failed_cost_cny"] == 0.005240
    assert report["no_useful_output_cost_cny"] == 0.007860


def test_latency_partitions_and_missing_evidence():
    report = ctx43_cost.summarize_usage(
        [
            attempt(first_ms=0, elapsed_ms=100) | {"stage": "answer"},
            attempt(first_ms=20, elapsed_ms=200) | {"stage": "answer"},
            attempt(first_ms=None, cached_tokens=1) | {"stage": "summary"},
            attempt(first_ms=None, cached_tokens=None),
        ]
    )
    caches = report["latency_by_cache"]
    assert caches["cold"]["first_ms"] == {"observed": 2, "p50": 10, "p95": 19}
    assert caches["cold"]["elapsed_ms"] == {"observed": 2, "p50": 150, "p95": 195}
    assert caches["warm"]["first_ms"] == {"observed": 0, "p50": None, "p95": None}
    assert caches["unknown"]["attempts"] == 1
    assert report["latency_by_stage"]["answer"] == caches["cold"]
    assert report["latency_by_stage"]["summary"]["elapsed_ms"]["p95"] == 120
    assert report["failed_cost_cny"] is None
    assert report["no_useful_output_cost_cny"] is None


def test_empty_and_zero_records_are_distinct():
    empty = ctx43_cost.summarize_usage([])
    assert empty["attempts"] == 0
    assert empty["cost_cny"] is None
    assert empty["latency_by_cache"]["cold"]["elapsed_ms"]["p50"] is None
    free = attempt(input_tokens=0, output_tokens=0) | {"failed": False, "useful_output": True}
    report = ctx43_cost.summarize_usage([free])
    assert report["cost_cny"] == report["failed_cost_cny"] == 0
    assert report["no_useful_output_cost_cny"] == 0


@pytest.mark.parametrize("field", [*BASE, "price_in", "price_out"])
@pytest.mark.parametrize("value", [-1, False, True, math.inf, -math.inf, math.nan, "1"])
def test_invalid_numbers_are_rejected(field, value):
    with pytest.raises(ValueError):
        attempt(**{field: value})


@pytest.mark.parametrize(
    "changes",
    [
        {"estimated": None},
        {"elapsed_ms": None},
        {"price_in": None},
        {"cached_tokens": 2277},
        {"first_ms": 121},
        {"input_tokens": 1.5},
        {"output_tokens": 0.0},
        {"cached_tokens": 1.0},
        {"estimated": 2.0},
        {"price_out": 1e308, "output_tokens": 10_000_000},
    ],
)
def test_invalid_or_inconsistent_measurements(changes):
    with pytest.raises(ValueError):
        attempt(**changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"failed": 1},
        {"useful_output": 0},
        {"stage": ""},
        {"cost_cny": False},
        {"cost_cny": 0},
        {"cost_cny": None},
        {"elapsed_ms": math.nan},
        {"cached_tokens": -1},
    ],
)
def test_summary_revalidates_deserialized_rows(changes):
    with pytest.raises(ValueError):
        ctx43_cost.summarize_usage([attempt() | changes])
