"""Only in-memory synthetic comparison projections."""

import json
from copy import deepcopy

import pytest

from scripts import eval42_uncertainty as stats
from tests.unit.test_e41_compare import _row
from tests.unit.test_e42_evidence import _sample


def _rows(*pairs):
    return [
        _row(i, arm, rep, int(score), latency=100, cost=10)
        for i, pair in enumerate(pairs)
        for arm, outcomes in zip(("baseline", "candidate"), pair, strict=True)
        for rep, score in enumerate(outcomes)
    ]


def _run(rows, domains=("refund", "refund"), parent=True, k=3):
    return stats.quantify(rows, domains=list(domains), repetitions=k, parent_succeeded=parent)


def test_swapped_repeat_labels_cannot_reverse_the_estimate():
    _, rows = _sample("HOLDOUT")  # In-memory synthetic records with both bindings.
    result = _run(rows, ["research"])
    assert result["overall"]["estimates"]["pass_rate_delta"]["estimate"] == -1
    for row in rows:
        if row["rep"]:
            row["arm"] = "baseline" if row["arm"] == "candidate" else "candidate"
    with pytest.raises(ValueError, match="arm binding"):
        _run(rows, ["research"])


@pytest.mark.parametrize("field", ["agent_version_id", "resolved_spec_hash"])
@pytest.mark.parametrize("damage", ["missing", "empty", "drift", "shared", "absent"])
def test_incomplete_or_conflicting_bindings_are_rejected(field, damage):
    _, rows = _sample("HOLDOUT")
    if damage == "missing":
        rows[-1]["obs"].pop(field)
    elif damage == "empty":
        for row in rows:
            row["obs"][field] = " "
    elif damage == "drift":
        rows[-1]["obs"][field] = "a" * 64
    elif damage == "shared":
        for row in rows:
            row["obs"][field] = rows[0]["obs"][field]
    else:
        for row in rows:
            row["obs"].pop(field)
    with pytest.raises(ValueError, match="arm binding"):
        _run(rows, ["research"])


def test_stripped_native_bindings_are_not_legacy_simulations():
    _, rows = _sample()
    for row in rows:
        row["obs"].pop("resolved_spec_hash")
        row["obs"].pop("agent_version_id")
    with pytest.raises(ValueError, match="arm binding"):
        _run(rows, ["research"], k=1)


def test_stratification_keeps_family_repeats_and_plan_weights():
    # Two opposite homogeneous strata, unequal sizes. Pooling would invent variation.
    rows = _rows(*([("000", "111")] * 3 + [("111", "000")] * 2))
    domains = ["education", "education_synthetic", "education", "refund", "refund"]
    report = _run(rows, domains)
    summary = report["overall"]
    assert summary["draws"] == 20_000 and report["seed"] == 41225
    assert summary["paired"]["wins"] == 9 and summary["paired"]["losses"] == 6
    assert summary["paired"]["stable"]["wins"] == 3
    assert summary["paired"]["stable"]["losses"] == 2
    for key in ("pass_rate_delta", "all_pass_rate_delta"):
        metric = summary["estimates"][key]
        assert metric["estimate"] == 0.2
        assert metric["interval95"] is None and metric["unavailable_reason"] == "degenerate"
        assert f"domain_regression:refund:{key}" in report["warnings"]
    assert "domain_regression:refund:action_ok" in report["warnings"]
    assert summary["estimates"]["both_correct_p50_delta_ms"]["estimate"] is None
    assert report["by_domain"]["education"]["families"] == 3
    assert "small_domain" in report["warnings"]
    assert not report["recommend_switch"] and report["decision"] == "KEEP_DEFAULT"
    encoded = json.dumps(report, allow_nan=False)
    assert "private-" not in encoded and "input_hash" not in encoded


def test_cluster_extremes_reproducible_and_no_conditioning_away_zero_denominators():
    rows = _rows(("111", "000"), ("000", "111"))
    original = deepcopy(rows)
    result = _run(rows)
    assert _run(rows[::-1]) == result and original == rows
    stats_out = result["overall"]["estimates"]
    assert stats_out["pass_rate_delta"]["interval95"] == [-1, 1]
    assert stats_out["consistent_rate_delta"]["estimate"] == 0
    price = stats_out["cost_per_success_delta_micro"]
    assert price["estimate"] == 0 and price["interval95"] is None
    assert price["unavailable_reason"] == "undefined_draws"
    assert 0 < price["defined_draws"] < 20_000


def test_success_cost_and_conditional_latency_have_different_denominators(monkeypatch):
    monkeypatch.setattr(stats, "_DRAWS", 200)
    rows = _rows(("100", "111"), ("010", "011"))
    for row in rows:
        if row["arm"] == "candidate":
            row["cost_micro"] = 12
            row["latency_ms"] = 130 if row["i"] == row["rep"] else 80
    report = _run(rows)
    summary = report["overall"]
    out = summary["estimates"]
    assert out["pass_rate_delta"]["estimate"] == 0.5
    assert out["all_pass_rate_delta"]["estimate"] == 0.5
    assert out["consistent_rate_delta"]["estimate"] == 0.5
    assert summary["all_pass_mcnemar_p_unadjusted"] == 1
    assert summary["paired"]["both_correct"] == 2
    assert out["both_correct_rate"]["estimate"] == 2 / 6
    assert out["paired_p50_delta_ms"]["estimate"] == -20
    assert out["paired_p95_delta_ms"]["estimate"] == 30
    assert out["both_correct_p50_delta_ms"]["estimate"] == 30
    assert "slower_both_correct_median" in report["warnings"]
    assert "higher_total_cost" in report["warnings"]
    assert out["cost_per_success_delta_micro"]["estimate"] == 72 / 5 - 60 / 2
    assert out["cost_per_success_relative_change"]["estimate"] == pytest.approx(-0.52)


def test_marginal_latency_is_distinct_from_paired_differences(monkeypatch):
    monkeypatch.setattr(stats, "_DRAWS", 100)
    rows = _rows(("111", "111"), ("111", "111"))
    for row in rows:
        times = (10, 20, 100) if row["arm"] == "baseline" else (100, 10, 20)
        row["latency_ms"] = times[row["rep"]]
    out = _run(rows)["overall"]["estimates"]
    assert out["overall_p50_change_ms"]["estimate"] == 0
    assert out["overall_p95_change_ms"]["estimate"] == 0
    assert out["paired_p50_delta_ms"]["estimate"] == -10
    assert out["paired_p95_delta_ms"]["estimate"] == 90


def test_all_failed_is_neither_reliable_success_nor_free(monkeypatch):
    monkeypatch.setattr(stats, "_DRAWS", 100)
    rows = _rows(("000", "000"), ("000", "000"))
    for row in rows:
        row.update(latency_ms=0, cost_micro=0)
    report = _run(rows)
    assert report["complete"] and not report["recommend_switch"]
    assert {"all_failed", "zero_cost_arm", "no_discordant_pairs"} <= set(report["warnings"])
    summary = report["overall"]
    assert summary["arms"]["candidate"]["always_failed"] == 2
    assert summary["arms"]["candidate"]["all_passed"] == 0
    assert summary["all_pass_mcnemar_p_unadjusted"] is None
    assert all(m["interval95"] is None for m in summary["estimates"].values())
    for key in ("cost_per_success_delta_micro", "paired_p50_delta_ms"):
        assert summary["estimates"][key]["estimate"] is None


@pytest.mark.parametrize(
    "gap", ["empty", "slot", "task", "audit", "latency_ms", "cost_micro", "parent"]
)
def test_no_partial_inference(gap):
    rows = _rows(("111", "111"), ("111", "111"))
    if gap == "empty":
        rows.clear()
    elif gap == "slot":
        rows.pop()
    elif gap == "audit":
        rows[0]["obs"]["transaction_audit"]["disagreement"] = True
    elif gap != "parent":
        rows[0][gap] = None
    result = _run(rows, parent=gap != "parent")
    assert result["overall"] is None and not result["by_domain"]
    assert result["warnings"] == ["parent_failed" if gap == "parent" else "incomplete_readback"]
    assert not result["recommend_switch"]


def test_compare_rejects_duplicate_slots_and_repeated_input_is_not_independent():
    rows = _rows(("111", "111"), ("111", "111"))
    with pytest.raises(ValueError, match="Duplicate comparison slot"):
        _run(rows + rows[:1])
    binding = rows[0]["obs"]["transaction_audit"]["input_hash"]
    for row in rows:
        obs = row["obs"]
        obs["transaction_audit"]["input_hash"] = binding
        obs["business_outcome"]["observed"]["input_hash"] = binding
    result = _run(rows)
    assert result["overall"] is None and "reused_family_input" in result["warnings"]


def test_single_repeat_never_says_three_or_measures_consistency():
    result = _run(_rows(("0", "1")), ["research"], k=1)
    assert "unverified_arm_binding" in result["warnings"]
    assert "singleton_domain" in result["warnings"]
    assert "all_pass_is_for_planned_k_not_three" in result["warnings"]
    summary = result["overall"]
    assert summary["draws"] == 0
    assert summary["estimates"]["consistent_rate_delta"]["estimate"] is None
