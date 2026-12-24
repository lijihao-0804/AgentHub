"""Synthetic, in-memory expert panel checks."""

import json
from types import MappingProxyType

import pytest

from packages.evaluation.calibration.expert_pairs import compare_experts

P, R = "PASS", "REJECT"


def _row(i, votes, family=99):
    return {"item_hash": f"{i:064x}", "family_hash": f"{family:064x}", "votes": votes}


def test_item_weighting_ties_and_consensus_boundary():
    plan = [_row(10, [P] * 4 + [R]), _row(11, [P, R]), _row(12, [R, R, P])]
    predictions = MappingProxyType({f"{10:064X}": P, f"{11:064x}": R, f"{12:064x}": R})
    report = compare_experts(plan, predictions)
    assert report["diagnostic_only"] is True
    for row in plan:
        for field in ("item_hash", "family_hash"):
            assert row[field] not in json.dumps(report, allow_nan=False)
    assert report["high_consensus"]["items"] == 1
    assert report["low_consensus"]["items"] == 2
    overall = report["overall"]
    assert overall["human_pairwise_agreement"] == pytest.approx((0.6 + 0 + 1 / 3) / 3)
    assert overall["model_vs_single_agreement"] == pytest.approx((0.8 + 0.5 + 2 / 3) / 3)
    assert overall["ties"] == 1
    assert overall["tie_rate"] == 1 / 3
    assert overall["majority"]["plan_agreement"] == 2 / 3
    for key in ("coverage", "agreement", "cohen_kappa", "macro_f1"):
        assert overall["majority"][key] == 1
    assert compare_experts(plan[::-1], predictions) == report


def test_missing_abstain_and_family_collapse():
    plan = [_row(i, [R, R], i // 2) for i in range(6)] + [_row(6, [P, P]), _row(7, [P, P])]
    decisions = [P, P, R, R, "ABSTAIN", None, R]
    predictions = {f"{i:064x}": d for i, d in enumerate(decisions)}
    report = compare_experts(plan, predictions)
    overall = report["overall"]
    assert (overall["items"], overall["missing"], overall["abstained"]) == (8, 2, 1)
    assert overall["coverage"] == 5 / 8
    assert overall["model_vs_single_agreement"] == 2 / 8
    majority = overall["majority"]
    assert majority["agreement"] == 2 / 5
    assert majority["plan_agreement"] == 2 / 8
    assert majority["cohen_kappa"] == pytest.approx(-4 / 11)
    assert majority["macro_f1"] == pytest.approx(2 / 7)
    assert majority["false_pass"] == 2
    assert majority["false_pass_rate"] == 2 / 6
    assert majority["false_reject"] == 1
    assert majority["false_reject_rate"] == 1 / 2
    family = overall["family_error_pass_diagnostics"]
    assert family["reject_count"] == 3
    assert family["error_pass_count"] == family["unresolved_count"] == 1
    assert family["upper_95"] == pytest.approx(0.8646496378)
    assert family["worst_case_upper_95"] == pytest.approx(0.95 ** (1 / 3))
    assert report["low_consensus"]["coverage"] is None


def test_undefined_metrics_and_zero_errors():
    tied = compare_experts([_row(0, [R, P])], {})["overall"]
    assert tied["model_vs_single_agreement"] == tied["coverage"] == 0
    assert tied["majority"]["agreement"] is None
    assert tied["majority"]["macro_f1"] is None
    assert tied["family_error_pass_diagnostics"]["upper_95"] is None
    plan = [_row(i, [R, R], i) for i in range(59)]
    overall = compare_experts(plan, {r["item_hash"]: R for r in plan})["overall"]
    assert overall["majority"]["cohen_kappa"] is None
    assert overall["majority"]["false_reject_rate"] is None
    assert overall["family_error_pass_diagnostics"]["upper_95"] == pytest.approx(
        1 - 0.05 ** (1 / 59)
    )


def test_large_panel_bound():
    plan = [_row(i, [R, R], i) for i in range(1200)]
    decisions = {row["item_hash"]: P if i else R for i, row in enumerate(plan)}
    family = compare_experts(plan, decisions)["overall"]["family_error_pass_diagnostics"]
    assert family["upper_95"] == pytest.approx(0.95 ** (1 / 1200), abs=1e-12)


_VALID = _row(10, [P, R])
_KEY = _VALID["item_hash"]


@pytest.mark.parametrize(
    "plan,predictions",
    [
        ([], {}),
        ((_VALID,), {}),
        ([None], {}),
        ([_VALID, dict(_VALID, item_hash=_KEY.upper())], {}),
        ([dict(_VALID, text="private")], {}),
        ([dict(_VALID, item_hash="a" * 63)], {}),
        ([dict(_VALID, family_hash="g" * 64)], {}),
        ([_VALID], []),
        ([_VALID], {_KEY: P, _KEY.upper(): P}),
        ([_VALID], {"b" * 64: P}),
        ([_VALID], {1: R}),
        *[([_VALID], {_KEY: value}) for value in [True, [], "pass", "UNKNOWN", ""]],
        *[([_row(1, votes)], {}) for votes in [(P, R), [P], [P, None], [P, "ABSTAIN"], [R, 1]]],
    ],
)
def test_rejects_invalid_inputs(plan, predictions):
    with pytest.raises(ValueError) as error:
        compare_experts(plan, predictions)
    assert _KEY not in str(error.value)
    assert "private" not in str(error.value)
