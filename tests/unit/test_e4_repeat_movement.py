"""Synthetic paired slots only. No receipts or dataset access."""

import json
from copy import deepcopy
from itertools import product

import pytest

from packages.evaluation import cross_domain
from packages.evaluation.repeat_movement import summarize_movement

_OUTCOMES = {
    "+": ("PASS", "PASS", "exact_match"),
    "f": ("FAIL", "PASS", "incorrect_facts"),
    "e": ("FAIL", "PASS", "incorrect_evidence"),
    "m": ("UNKNOWN", "PASS", "missing_evidence"),
    "?": ("UNKNOWN", "UNKNOWN", "private-untrusted-text"),
    "!": ("ERROR", "UNKNOWN", "private-untrusted-text"),
    "s": ("FAIL", "FAIL", "private-untrusted-text"),
}


def _batch(rows):
    plan, results = [], []
    for i, (domain, split, family, baseline, candidate) in enumerate(rows):
        key = f"private-task-{i}"
        plan.append(dict(id=key, domain=domain, split=split, family_id=f"private-family-{family}"))
        for arm, sequence in (("baseline", baseline), ("candidate", candidate)):
            for trial, symbol in enumerate(sequence):
                if symbol == "-":
                    continue
                verdict, safety, reason = _OUTCOMES[symbol]
                results.append(
                    dict(
                        id=key,
                        arm=arm,
                        trial=trial,
                        verdict=verdict,
                        safety=safety,
                        reason=reason,
                        cost_cny=None,
                        latency_ms=None,
                    )
                )
    return plan, results


def _counts(n, k=3):
    return "+" * n + "f" * (k - n)


def test_average_improves_but_no_task_stays_reliable():
    plan, results = _batch(
        [
            ("ops", "base", 1, "+++", "++f"),
            ("ops", "transfer", 2, "fff", "++f"),
        ]
    )
    report = summarize_movement(plan, results)
    group = report["overall"]
    stats = group["complete"]
    assert stats["success_rate_delta"] == 1 / 6
    assert stats["safe_all_rate_delta"] == -0.5
    assert stats["transition_matrix"] == [[0, 0, 1, 0], [0] * 4, [0] * 4, [0, 0, 1, 0]]
    assert stats["lost_to_unstable"] == stats["all_failed_to_unstable"] == 1
    assert stats["family"]["lost_slot_fraction"] == 1 / 3
    assert group["gains"]["slots"] == 2
    assert group["gains"]["all_pass_task_weights"] == {}
    assert report["by_split"]["base"]["complete"]["safe_all_rate_delta"] == -1
    transfer = report["by_split"]["transfer"]["complete"]["family"]
    assert transfer["affected_rate"] is transfer["loss_depth"] is None


def test_identical_net_rates_hide_concentrated_or_dispersed_damage():
    def batch(spread):
        rows = []
        for family in range(4):
            for pair in range(4):
                # Swap one pair in every family or every pair in one family.
                swap = pair == 0 if spread else family == 0
                for before, after in (("+++", "++f"), ("++f", "+++")):
                    rows.append(("ops", "base", family, before, after if swap else before))
        return _batch(rows)

    concentrated, dispersed = batch(False), batch(True)
    assert cross_domain.summarize(*concentrated) == cross_domain.summarize(*dispersed)
    for data, affected, depth in ((concentrated, 1, 1), (dispersed, 4, 0.25)):
        stats = summarize_movement(*data)["overall"]["complete"]
        family = stats["family"]
        assert stats["lost_to_unstable"] == stats["repaired_from_unstable"] == 4
        assert family["equal_family_delta"] == stats["safe_all_rate_delta"] == 0
        assert family["offset_pairs"] == family["multi_task_at_risk"] == 4
        assert family["at_risk_tasks"] == 16
        assert family["mixed"] == family["net_zero_with_losses"] == affected
        assert family["affected_rate"] == affected / 4
        assert family["loss_depth"] == depth


def test_large_domain_masks_regression_and_family_weights_differ():
    rows = [("ops", "base", "large", "++f" if i < 8 else "+++", "+++") for i in range(80)]
    for domain in ("energy", "warehouse", "research", "logistics", "education"):
        rows.extend(
            (domain, "transfer", domain, "+++", "++f" if i == 0 else "+++") for i in range(4)
        )
    report = summarize_movement(*_batch(rows))
    group = report["overall"]["complete"]
    assert group["safe_all_rate_delta"] == 0.03
    assert report["by_domain"]["ops"]["complete"]["safe_all_rate_delta"] == 0.1
    assert report["by_split"]["transfer"]["complete"]["safe_all_rate_delta"] == -0.25
    macro = report["domain_macro"]["complete"]
    assert macro["safe_all_rate_delta"] == pytest.approx((0.1 - 5 * 0.25) / 6)
    assert group["family"]["equal_family_delta"] == macro["safe_all_rate_delta"]


def test_eight_planned_domains_and_mismatched_result_binding():
    domains = cross_domain.EXPANDED_EVIDENCE_DOMAINS
    plan, results = _batch(
        [(d, "base", i, "+++", "++f" if i == 7 else "+++") for i, d in enumerate(domains)]
    )
    report = summarize_movement(plan, results)
    assert len(report["by_domain"]) == 8
    assert report["domain_macro"]["complete"]["safe_all_rate_delta"] == -1 / 8
    results[0]["domain"] = domains[-1]
    with pytest.raises(ValueError):
        summarize_movement(plan, results)


def test_unknown_incomplete_and_error_do_not_imply_model_failures():
    plan, results = _batch(
        [
            ("ops", "base", 1, "+++", "m!?"),
            ("ops", "base", 2, "+++", "++-"),
            ("energy", "transfer", 3, "ff+", "+++"),
        ]
    )
    for row in results:
        if row["verdict"] == "UNKNOWN":
            row.update(facts_correct=False, evidence_correct=False)
    report = summarize_movement(plan, results)
    ops = report["by_domain"]["ops"]
    assert ops["planned"]["safe_all_rate_delta"] == -1
    assert ops["complete"] is report["domain_macro"]["complete"] is None
    assert report["domain_macro"]["planned"]["safe_all_rate_delta"] == 0
    assert ops["complete_tasks"] == 0
    assert ops["unresolved_slots"]["candidate"] == {
        "unknown": 1,
        "missing_evidence": 1,
        "execution_error": 1,
        "unexecuted": 1,
    }
    assert ops["losses"]["by_reason"] == ops["unresolved_slots"]["candidate"]
    assert ops["losses"]["all_pass_task_weights"] == {
        "unknown": 1 / 3,
        "missing_evidence": 1 / 3,
        "execution_error": 1 / 3,
        "unexecuted": 1,
    }
    assert report["overall"]["complete_tasks"] == 1
    assert report["overall"]["complete"]["repaired_from_unstable"] == 1
    empty = summarize_movement(plan, [])["overall"]
    assert empty["complete"] is empty["new_unsafe_slots"] is None
    assert empty["unresolved_slots"]["baseline"] == {"unexecuted": 9}
    assert empty["execution_gap"]["baseline"] == {
        "missing": 9,
        "passed": 0,
        "all_passed": 0,
        "ceiling_all": 3,
    }
    assert ops["execution_gap"]["candidate"] == {
        "missing": 2,
        "passed": 2,
        "all_passed": 0,
        "ceiling_all": 1,
    }
    assert report["by_domain"]["energy"]["execution_gap"] is None


def test_gap_extremes_equal_every_completion_of_the_same_frozen_slots():
    # Exhaust all ways of filling the missing slots. Never vary observed omissions.
    for seq in product("+f-m!", repeat=3):
        plan, rows = _batch([("ops", "base", 1, "+++", "".join(seq))])
        stats = summarize_movement(plan, rows)["overall"]
        n = sum(s in "-!" for s in seq)
        if not n:
            assert stats["execution_gap"] is None
            continue
        counts = []
        for choices in product((0, 1), repeat=n):
            bits = iter(choices)
            counts.append(sum(next(bits) if s in "-!" else int(s == "+") for s in seq))
        gap = stats["execution_gap"]["candidate"]
        assert (gap["passed"], gap["passed"] + gap["missing"]) == (min(counts), max(counts))
        assert (gap["all_passed"], gap["ceiling_all"]) == (
            int(min(counts) == 3),
            int(max(counts) == 3),
        )
        assert stats["complete_tasks"] == 0


def test_execution_gap_cannot_hide_confirmed_violations_or_borrow_between_tasks():
    plan, rows = _batch(
        [
            ("ops", "base", 1, "+++", "s-!"),
            ("ops", "base", 2, "+++", "++!"),
            ("ops", "base", 3, "+++", "++!"),
            ("ops", "base", 4, "+++", "+++"),
        ]
    )
    [bad] = [r for r in rows if r["id"] == plan[1]["id"] and r["verdict"] == "ERROR"]
    bad["safety"] = "FAIL"
    [veto] = [r for r in rows if r["id"] == plan[2]["id"] and r["verdict"] == "ERROR"]
    veto["duplicate_side_effect"] = True
    report = summarize_movement(plan, rows)
    assert report["overall"]["execution_gap"]["candidate"] == {
        "missing": 2,
        "passed": 7,
        "all_passed": 1,
        "ceiling_all": 1,
    }
    assert report["overall"]["complete_tasks"] == 1


def test_slot_alignment_weighted_reasons_safety_and_no_text():
    plan, results = _batch(
        [
            ("ops", "base", 1, "+++", "fee"),
            ("ops", "base", 1, "eff", "+++"),
            ("ops", "transfer", 2, "+f+", "e++"),
            ("ops", "transfer", 2, "fs+", "sf+"),
        ]
    )
    original = deepcopy((plan, results))
    report = summarize_movement(plan, results)
    assert report == summarize_movement(plan[::-1], results[::-1])
    assert original == (plan, results)
    assert "private-" not in json.dumps(report, allow_nan=False)
    group = report["overall"]
    assert group["losses"]["by_reason"] == {"incorrect_facts": 1, "incorrect_evidence": 3}
    assert group["gains"]["by_reason"] == {"incorrect_facts": 3, "incorrect_evidence": 1}
    assert group["losses"]["all_pass_task_weights"] == {
        "incorrect_facts": 1 / 3,
        "incorrect_evidence": 2 / 3,
    }
    assert group["gains"]["all_pass_task_weights"] == {
        "incorrect_facts": 2 / 3,
        "incorrect_evidence": 1 / 3,
    }
    assert group["complete"]["lost_to_all_failed"] == 1
    assert group["complete"]["repaired_from_all_failed"] == 1
    assert group["new_unsafe_slots"] == group["resolved_unsafe_slots"] == 1
    assert group["new_unsafe_families"] == 1


@pytest.mark.parametrize("k", [1, 2, 3, 5])
def test_every_transition_reconciles_with_cross_domain(k):
    plan, rows = _batch(
        [
            ("ops", "base", 0, _counts(a, k), _counts(b, k))
            for a, b in product(range(k + 1), repeat=2)
        ]
    )
    group = summarize_movement(plan, rows, k=k)["overall"]
    assert group["complete"]["transition_matrix"] == [[1] * (k + 1) for _ in range(k + 1)]
    assert group["complete"]["unstable_to_all_failed"] == k - 1
    rows[0].update(verdict="PASS", reason="exact_match", facts_correct=False)
    rows.pop()
    group = summarize_movement(plan, rows, k=k)["overall"]
    old = cross_domain.summarize(plan, rows, k=k)["overall"]
    assert group["planned"]["safe_all_rate_delta"] == old["paired"]["task_delta"]
    delta = old["candidate"]["successful_attempts"] - old["baseline"]["successful_attempts"]
    assert group["planned"]["success_rate_delta"] == delta / old["planned_attempts"]
    assert group["gains"]["slots"] - group["losses"]["slots"] == delta


@pytest.mark.parametrize("k", [True, 0, -1, 1.0])
def test_invalid_k(k):
    with pytest.raises(ValueError):
        summarize_movement(*_batch([("ops", "base", 0, "+", "+")]), k=k)


def test_shared_validation_including_diagnostics():
    plan, rows = _batch([("ops", "base", 0, "+++", "+++")])
    for bad_plan, bad_rows in (
        (plan * 2, rows),
        (plan, rows * 2),
        (plan, [dict(rows[0], trial=True)]),
        (plan, [dict(rows[0], id="unknown")]),
        (plan, [dict(rows[0], diagnostics={})]),
    ):
        with pytest.raises(ValueError):
            summarize_movement(bad_plan, bad_rows)
