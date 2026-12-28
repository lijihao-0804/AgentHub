"""Disclosure-safe block counts must reproduce a full paired experiment."""

import json
from copy import deepcopy
from dataclasses import asdict

import pytest

from packages.evaluation.statistics.paired_contrast import PairedValue, paired_contrast
from scripts.paired_block_audit import _unique, calculate, verify


def sample():
    return dict(
        seed=107,
        resamples=252,
        denominators={"business": 5, "qa": 3},
        blocks={
            "business": [[3, 1, 2, 2, 0, 1], [2, 2, 1, 0, 1, 1]],
            "qa": [[1, 0, 0, 0, 1, 0], [1, 0.5, 0.75, 1, 0, 0], [1, 0.8, 0, 0, 0, 1]],
        },
    )


def test_cluster_totals_reproduce_raw_pair_comparisons():
    data = sample()
    pairs = [
        PairedValue("a", "x", 1, 0),
        PairedValue("b", "x", 0, 1),
        PairedValue("c", "x", 0, 1),
        PairedValue("d", "y", 1, 1),
        PairedValue("e", "y", 1, 0),
    ]
    expected = asdict(paired_contrast(pairs, seed=107, bootstrap=252))
    result = calculate(data)
    assert {k: result["business"][k] for k in expected} == expected
    assert result["business"]["wins"] == 2 and result["business"]["ties"] == 1
    assert result["business"]["holm_p"] >= result["business"]["two_sided"]
    assert verify(data, json.loads(json.dumps(result))) == result


@pytest.mark.parametrize(
    "bad",
    [
        [True, 0, 0, 0, 1, 0],
        [0, 0, 0, 0, 0, 0],
        [1, 0.8, 0, 1, 0, 0],
        [1, None, 1, 0, 0, 1],
        [1, 1.01, 0, 0, 0, 1],
        [1, 0, 0, 1, 0, 0],
        [1, float("nan"), 0, 1, 0, 0],
        [1, 0, 1, 0, 1, 0],
        [1, 0, 1, 0, 0, 0],
        [1, 0, 1, 1, 0, 0, "trace"],
    ],
)
def test_bad_blocks(bad):
    plan = sample()
    plan["blocks"]["qa"][0] = bad
    with pytest.raises(ValueError):
        calculate(plan)


def test_dropping_an_endpoint_or_slot_is_not_a_valid_contrast():
    data = sample()
    missing = deepcopy(data)
    del missing["blocks"]["qa"]
    with pytest.raises(ValueError):
        calculate(missing)
    missing = deepcopy(data)
    missing["blocks"]["qa"].pop()
    with pytest.raises(ValueError):
        calculate(missing)
    result = calculate(data)
    result["business"]["difference"] = 0.8
    with pytest.raises(ValueError):
        verify(data, result)
    with pytest.raises(ValueError):
        _unique([("qa", 3), ("qa", 2)])


@pytest.mark.parametrize("block", [[3, 0, 1, 2, 0, 1], [3, 1, 3, 2, 0, 1], [3, 0, 1e-11, 0, 3, 0]])
def test_nonnegative_outcomes_rule_out_impossible_win_loss_counts(block):
    receipt = sample()
    receipt["blocks"]["business"][0] = block
    with pytest.raises(ValueError):
        calculate(receipt)


def test_number_fields_cannot_be_replaced_by_boolean_or_nonfinite_values():
    plan = sample()
    result = calculate(plan)
    for invalid in (True, float("nan"), float("inf")):
        result["business"]["before"] = invalid
        with pytest.raises(ValueError):
            verify(plan, result)


def test_followup_cannot_hide_a_changed_score_or_duplicate_a_family():
    from scripts.paired_block_audit import verify_report

    data = sample()
    result = calculate(data)
    followup = dict(family="probe", receipt=data, primary=deepcopy(result))
    report = dict(receipt=data, primary=result, additional_audits=[followup])
    assert verify_report(report) == result
    with pytest.raises(ValueError, match="Duplicate"):
        verify_report(dict(report, additional_audits=[followup, followup]))
    followup["primary"]["qa"]["wins"] += 1
    with pytest.raises(ValueError, match="does not match"):
        verify_report(report)
