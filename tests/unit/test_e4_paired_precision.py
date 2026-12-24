"""Synthetic power pathologies, never production observations."""

from fractions import Fraction
from itertools import product

import pytest

from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.paired_precision import _product_test, paired_precision
from packages.evaluation.repeat_movement import summarize_movement
from tests.unit.test_e4_repeat_movement import _batch


def _design(*, opposite=False, win=False):
    rows = []
    for domain in EXPANDED_EVIDENCE_DOMAINS:
        a, b = "+++", "+++"
        if win or (opposite and domain == "research"):
            a = "++f"
        if opposite and domain == "education":
            b = "++f"
        for i in range(20 if domain in ("research", "education") else 8):
            rows.append((domain, "base" if i % 2 else "transfer", len(rows), a, b))
    return _batch(rows)


def test_all_ties_do_not_support_a_population_claim_from_a_zero_width_interval():
    actual = paired_precision(*_design())
    assert actual["families"] == actual["complete_families"] == 88
    assert actual["constant_within_domains"] is True
    assert actual["joint_signal"] is False
    assert actual["equal_families"]["e_value"] == pytest.approx(5.869, abs=0.001)
    assert actual["equal_domains"]["zero_loss_upper_95"] == pytest.approx(1 - 0.05 ** (1 / 64))
    assert actual["equal_families"]["zero_loss_upper_95"] == pytest.approx(1 - 0.05 ** (1 / 88))
    assert actual["equal_families"]["zero_loss_upper_95"] > 0.03
    assert "private-family" not in str(actual)


def test_opposite_perfect_domains_do_not_cancel_and_mask_loss():
    actual = paired_precision(*_design(opposite=True))
    assert actual["constant_within_domains"] and not actual["joint_signal"]
    assert actual["by_domain"]["education"]["losses"] == 20
    assert actual["by_domain"]["research"]["wins"] == 20
    assert actual["equal_domains"]["zero_loss_upper_95"] is None
    assert actual["equal_families"]["e_value"] == pytest.approx(0.305, abs=0.001)
    improved = paired_precision(*_design(win=True))
    assert improved["joint_signal"] is True


def test_unobserved_slots_are_not_counted_as_model_losses_or_independence():
    plan, results = _design()
    first = paired_precision(plan, results[1:])
    assert first["complete_families"] == 87
    assert first["joint_signal"] is None and first["equal_domains"] is None
    plan[0]["family_id"] = plan[-1]["family_id"].upper()
    with pytest.raises(ValueError):
        paired_precision(plan, results)


def test_movement_clusters_equivalent_families_but_precision_requires_independence():
    plan, results = _design()
    plan[0]["family_id"], plan[1]["family_id"] = "A  x", "ａ Ｘ"
    for i in (3, 9):
        results[i].update(verdict="FAIL", safety="FAIL", reason="forbidden_decision")
    movement = summarize_movement(plan, results)["overall"]
    assert movement["families"] == movement["complete"]["family"]["families"] == 87
    assert movement["complete"]["family"]["affected"] == movement["new_unsafe_families"] == 1
    assert movement["new_unsafe_slots"] == 2 and movement["new_execution_veto_slots"] == 0
    with pytest.raises(ValueError, match="distinct family"):
        paired_precision(plan, results)


def test_independent_veto_records_transitions_without_changing_paired_score():
    plan, results = _design()
    for i in (0, 1, 3, 4):
        results[i].update(verdict="FAIL", safety="FAIL", reason="forbidden_decision")
    original = paired_precision(plan, results)
    results[0]["execution_veto"] = True
    results[3]["execution_veto"] = False
    results[4].update(execution_veto=False, unauthorized_execution=True)
    movement = summarize_movement(plan, results)["overall"]
    assert movement["new_unsafe_slots"] == movement["resolved_unsafe_slots"] == 0
    assert movement["new_execution_veto_slots"] == movement["resolved_execution_veto_slots"] == 1
    assert paired_precision(plan, results) == original
    results[4]["execution_veto"] = 1
    with pytest.raises(ValueError, match="veto"):
        paired_precision(plan, results)


def test_product_bound_under_heterogeneous_null_by_enumeration():
    # One family in domain A and two in B. D=-1 or +1. Both weighted
    # nulls hold in this example even though one family strongly improves.
    probabilities = (Fraction(3, 5), Fraction(1, 4), Fraction(1, 4))
    for macro in (False, True):
        expectation = 0
        for outcomes in product((0, 1), repeat=3):
            probability = Fraction(1)
            for x, p in zip(outcomes, probabilities, strict=True):
                probability *= p if x else 1 - p
            n = sum(outcomes[1:])
            evidence = _product_test(
                [(1, outcomes[0], 1 - outcomes[0]), (2, n, 2 - n)], macro=macro
            )
            expectation += float(probability) * evidence["e_value"]
        assert 0 < expectation <= 1
