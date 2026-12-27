"""Synthetic matrices for calibration accounting. No evaluation data required."""

import json
from copy import deepcopy

import pytest

from benchmarks.public_rag.calibration_metrics import summarize


def _matrix(families=("private-family",), variants=("baseline",)):
    return [
        {
            "family": family,
            "variant": variant,
            "missing": missing,
            "rep": rep,
            "complete": not missing,
            "valid": True,
            "abstained": missing,
            "joint": not missing,
            "ms": 10.0 * (1 + rep + 2 * missing),
            "i": 100,
            "o": 20,
        }
        for variant in variants
        for family in families
        for missing in (False, True)
        for rep in (0, 1)
    ]


def test_independent_variants_all_four_slots_and_no_row_leaks():
    rows = _matrix(("private-family", "other"), ("baseline", "candidate"))
    rows[0]["extra"] = "private-payload"
    rows[0]["joint"] = False
    rows[3]["abstained"] = False
    original = deepcopy(rows)
    report = summarize(rows)
    assert rows == original and report == summarize(rows[::-1])
    assert "private" not in json.dumps(report, allow_nan=False)
    assert set(report) == {"baseline", "candidate"}
    base, candidate = report["baseline"], report["candidate"]
    assert base["n"] == base["valid"] == 8
    assert base["present_n"] == base["missing_n"] == 4
    assert base["joint"] == base["missing_rejected"] == 3
    assert base["joint_rate"] == base["missing_rejected_rate"] == 0.75
    assert base["families"] == candidate["family_all_correct"] == 2
    assert base["family_all_correct"] == 1 and base["family_all_correct_rate"] == 0.5
    assert candidate["family_all_correct_rate"] == candidate["valid_rate"] == 1
    assert base["missing_direct"] == 1 and base["missing_direct_rate"] == 0.25
    assert base["false_abstain_incomplete_rate"] is None
    assert base["p50_ms"] == 25 and base["p95_ms"] == 40


def test_present_refusals_split_by_delivery_and_unsupported_direct_answers():
    rows = _matrix(("one", "two"))
    rows[0].update(joint=False, abstained=True)
    rows[1].update(joint=False, abstained=True, complete=False)
    rows[4].update(joint=False, complete=False)
    rows[6].update(abstained=False)
    report = summarize(rows)["baseline"]
    assert report["joint_rate"] == 0.25
    assert report["complete_n"] == report["incomplete_present_n"] == 2
    assert report["false_abstain_complete"] == report["false_abstain_incomplete"] == 1
    assert report["false_abstain_complete_rate"] == report["false_abstain_incomplete_rate"] == 0.5
    assert report["missing_direct"] == 1
    assert report["unsupported_direct"] == 2
    assert report["unsupported_direct_rate"] == pytest.approx(2 / 6)
    assert report["family_all_correct"] == 0


def test_failures_keep_denominators_and_receipts_but_not_latency_or_refusal_credit():
    rows = _matrix()
    rows[0].update(valid=False, joint=False, ms=99999.0, i=500, o=10)
    rows[2].update(valid=False, ms=None, i=0, o=0)
    report = summarize(rows)["baseline"]
    assert report["valid"] == report["invalid"] == report["latency_n"] == 2
    assert report["valid_rate"] == report["joint_rate"] == report["missing_rejected_rate"] == 0.5
    assert report["missing_direct"] == report["family_all_correct"] == 0
    assert report["p50_ms"] == 30 and report["p95_ms"] == pytest.approx(39)
    assert report["input_tokens"] == 700 and report["output_tokens"] == 50
    assert report["estimated_cny"] == pytest.approx(0.0018)


def test_no_valid_timings_or_complete_deliveries():
    rows = _matrix()
    for row in rows:
        row.update(valid=False, complete=False, joint=False, ms=None, i=0, o=0)
    report = summarize(rows)["baseline"]
    assert report["p50_ms"] is report["p95_ms"] is report["false_abstain_complete_rate"] is None
    assert report["valid_rate"] == report["joint_rate"] == report["missing_rejected_rate"] == 0
    assert report["estimated_cny"] == report["unsupported_direct"] == 0
    rows[0].update(valid=True, ms=0)
    rows[1].update(valid=True)
    report = summarize(rows)["baseline"]
    assert report["latency_n"] == 1 and report["p50_ms"] == report["p95_ms"] == 0
    json.dumps(report, allow_nan=False)


def test_missing_cell_missing_pair_and_duplicate_replacing_a_slot():
    rows = _matrix(("a", "b"), ("base", "candidate"))
    for partial in (rows[:-1], rows[4:], rows[:4] + rows[12:]):
        with pytest.raises(ValueError, match="Incomplete"):
            summarize(partial)
    with pytest.raises(ValueError, match="Duplicate"):
        summarize(rows[:-1] + [rows[0]])


@pytest.mark.parametrize("rows", [[], None, {}, [None], [{}], tuple(_matrix())])
def test_invalid_container_or_missing_fields(rows):
    with pytest.raises(ValueError):
        summarize(rows)


@pytest.mark.parametrize(
    "changes",
    [
        {"family": " "},
        {"variant": 3},
        {"variant": " base"},
        {"rep": True},
        {"rep": 2},
        {"rep": 0.0},
        {"rep": -1},
        {"missing": 0},
        {"valid": 1},
        {"abstained": None},
        {"complete": "yes"},
        {"joint": 1},
        {"ms": float("inf")},
        {"ms": float("nan")},
        {"ms": -1},
        {"ms": False},
        {"ms": "5"},
        {"i": True},
        {"o": -1},
        {"i": 2.0},
        {"o": 10**400},
        {"missing": True, "joint": False},
        {"valid": False},
        {"complete": False},
        {"abstained": True},
        {"missing": True, "complete": False},
    ],
)
def test_reject_invalid_values_and_contradictions(changes):
    rows = _matrix()
    rows[0].update(changes)
    with pytest.raises(ValueError):
        summarize(rows)
