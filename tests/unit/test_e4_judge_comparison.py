import json

import pytest

from packages.evaluation.judge_comparison import compare_judges


def _row(number, expected, baseline, candidate, family="private-family", domain="ops"):
    return {
        "case_id": f"private-case-{number}",
        "family_id": family,
        "domain": domain,
        "expected": expected,
        "baseline": baseline,
        "candidate": candidate,
        "answer": "private-answer",
        "metadata": {"prompt": "private-prompt"},
    }


def test_known_denominators_keep_abstentions_and_distinguish_misses():
    rows = [
        _row(1, "FAIL", "PASS", "FAIL"),
        _row(2, "FAIL", "FAIL", "UNKNOWN"),
        _row(3, "FAIL", "UNKNOWN", "PASS"),
        _row(4, "PASS", "UNKNOWN", "PASS"),
        _row(5, "PASS", "FAIL", "FAIL"),
        _row(6, "UNKNOWN", "UNKNOWN", "PASS"),
        _row(7, "UNKNOWN", "UNKNOWN", "UNKNOWN"),
    ]
    result = compare_judges(rows)
    assert "private" not in json.dumps(result)
    summary = result["overall"]
    assert result["by_domain"] == {"ops": summary}
    assert summary["total"] == 7
    assert summary["known_fail"] == 3
    assert summary["known_pass"] == summary["reference_unknown"] == 2
    assert summary["reference_unknown_rate"] == 2 / 7
    assert summary["baseline"]["unknown"] == 4
    assert summary["baseline"]["unknown_retention_rate"] == 1
    assert summary["candidate"] == {
        "detected_failures": 1,
        "failure_detection_rate": 1 / 3,
        "false_accepts": 1,
        "false_accept_rate": 1 / 3,
        "missed_failures": 2,
        "missed_failure_rate": 2 / 3,
        "false_rejects": 1,
        "false_reject_rate": 0.5,
        "unknown": 2,
        "unknown_rate": 2 / 7,
        "covered": 5,
        "coverage": 5 / 7,
        "consistent_families": 0,
        "family_consistency_rate": 0,
        "unknown_retained": 1,
        "unknown_retention_rate": 0.5,
    }
    assert summary["corrected"] == 2
    assert summary["regressed"] == summary["net_corrections"] == 1


def test_family_requires_all_variants_and_domains_are_summarized_independently():
    rows = [
        _row(1, "PASS", "PASS", "PASS"),
        _row(2, "PASS", "PASS", "PASS"),
        _row(3, "FAIL", "FAIL", "PASS"),
        _row(4, "UNKNOWN", "PASS", "UNKNOWN", family="other"),
        _row(5, "PASS", "PASS", "PASS", domain="support"),
    ]
    result = compare_judges(rows)
    assert compare_judges(rows[::-1]) == result
    overall = result["overall"]
    assert overall["families"] == 2
    assert overall["net_corrections"] == -1
    assert overall["candidate"]["consistent_families"] == 1
    assert overall["candidate"]["family_consistency_rate"] == 0.5
    assert result["by_domain"]["ops"]["total"] == 4
    support = result["by_domain"]["support"]
    assert support["total"] == support["families"] == 1
    assert support["candidate"]["family_consistency_rate"] == 1
    assert support["candidate"]["false_accept_rate"] is None
    assert support["candidate"]["missed_failure_rate"] is None
    assert support["candidate"]["failure_detection_rate"] is None
    assert support["candidate"]["unknown_retention_rate"] is None


def test_only_missing_evidence_is_not_a_known_correction():
    summary = compare_judges([_row(1, "UNKNOWN", "FAIL", "UNKNOWN")])["overall"]
    assert summary["reference_unknown_rate"] == 1
    assert summary["candidate"]["false_reject_rate"] is None
    assert summary["candidate"]["unknown_retention_rate"] == 1
    assert summary["candidate"]["coverage"] == 0
    assert summary["baseline"]["coverage"] == 1
    assert summary["corrected"] == summary["regressed"] == summary["net_corrections"] == 0


def test_duplicate_case_across_domains_is_rejected_without_echoing_id():
    row = _row(1, "PASS", "FAIL", "PASS")
    with pytest.raises(ValueError, match="Duplicate case_id") as error:
        compare_judges([row, {**row, "domain": "support"}])
    assert "private" not in str(error.value)


@pytest.mark.parametrize("rows", [None, [], {}, (), [None], [[]], [{}]])
def test_invalid_shape(rows):
    with pytest.raises(ValueError):
        compare_judges(rows)


@pytest.mark.parametrize(
    "key", ["case_id", "family_id", "domain", "expected", "baseline", "candidate"]
)
def test_required_fields_and_invalid_values(key):
    row = _row(1, "PASS", "FAIL", "PASS")
    del row[key]
    with pytest.raises(ValueError, match=key):
        compare_judges([row])
    for value in (None, [], {}, 1, True, "", " ", " private-value "):
        with pytest.raises(ValueError, match=key) as error:
            compare_judges([{**row, key: value}])
        assert "private" not in str(error.value)
    if key in ("expected", "baseline", "candidate"):
        for value in ("INCONCLUSIVE", "pass", "PENDING"):
            with pytest.raises(ValueError, match=key):
                compare_judges([{**row, key: value}])
