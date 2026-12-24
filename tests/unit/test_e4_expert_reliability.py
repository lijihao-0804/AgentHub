"""Synthetic panels, a published aggregate reference and a row-level oracle."""

import json
from fractions import Fraction
from itertools import permutations
from random import Random
from types import MappingProxyType

import pytest

from packages.evaluation.calibration.expert_pairs import compare_experts
from packages.evaluation.calibration.expert_reliability import compare_reliability

P, R = "PASS", "REJECT"


def _row(i, family, votes):
    return {"item_hash": f"{i:064x}", "family_hash": f"{family:064x}", "votes": votes}


def test_published_binary_coincidences_and_one_family():
    # Krippendorff, Computing Alpha-Reliability, A, matrix [[10, 4], [4, 2]].
    panels = [[R, R]] * 5 + [[P, R]] * 4 + [[P, P]]
    result = compare_reliability([_row(i, 10, v) for i, v in enumerate(panels)], {})
    assert result["krippendorff_alpha"] == pytest.approx(2 / 21)
    assert result["human_pairwise_agreement"] == 0.6
    assert result["model_minus_human"] == -0.6
    assert result["bootstrap"]["draws"] == 0
    for metric in result["bootstrap"]["intervals"].values():
        assert metric == {"ci95": None, "defined_draws": 0, "defined_fraction": None}


def _discordance(votes):
    pairs = list(permutations(votes, 2))
    return Fraction(sum(a != b for a, b in pairs), len(pairs))


def test_variable_panel_exact_ordered_pair_oracle():
    panels = [[P, P], [R, P, R], [P, R, P, R]]
    pooled = sum(panels, [])
    observed = sum(len(v) * _discordance(v) for v in panels) / len(pooled)
    alpha = 1 - observed / _discordance(pooled)
    assert alpha == Fraction(1, 15)
    plan = [_row(i, i, v) for i, v in enumerate(panels)]
    result = compare_reliability(plan, {})
    assert result["krippendorff_alpha"] == pytest.approx(float(alpha))
    assert result["votes"] == 9
    assert result["human_pairwise_agreement"] == pytest.approx(5 / 9)
    assert compare_reliability([_row(i, i, [P, R]) for i in range(2)], {})[
        "krippendorff_alpha"
    ] == pytest.approx(-0.5)


def test_missing_zero_credit_and_private_reproducible_output():
    plan = [_row(i, 42 + i % 2, [P, R, R]) for i in range(10, 14)]
    predictions = MappingProxyType({f"{10:064X}": R, f"{11:064x}": "ABSTAIN", f"{12:064x}": None})
    result = compare_reliability(plan, predictions, seed=42)
    assert result["diagnostic_only"] is True
    assert (result["judged"], result["missing"], result["abstained"]) == (1, 2, 1)
    assert result["coverage"] == 0.25
    assert result["model_vs_single_agreement"] == 1 / 6
    assert result["model_minus_human"] == pytest.approx(-1 / 6)
    overall = compare_experts(plan, predictions)["overall"]
    for name in ("coverage", "human_pairwise_agreement", "model_vs_single_agreement"):
        assert result[name] == pytest.approx(overall[name])
    assert result == compare_reliability(plan[::-1], predictions, seed=42)
    encoded = json.dumps(result, allow_nan=False).lower()
    for row in plan:
        assert row["item_hash"] not in encoded
        assert row["family_hash"] not in encoded


def test_undefined_and_conditionally_defined_alpha():
    plan = [_row(0, 0, [P, P]), _row(1, 1, [P, P])]
    result = compare_reliability(plan, {})
    assert result["krippendorff_alpha"] is None
    intervals = result["bootstrap"]["intervals"]
    assert intervals["krippendorff_alpha"] == {
        "ci95": None,
        "defined_draws": 0,
        "defined_fraction": 0,
    }
    assert intervals["model_minus_human"]["ci95"] == [-1, -1]
    plan[1]["votes"] = [R, R]
    result = compare_reliability(plan, {}, seed=19)
    boot = result["bootstrap"]
    assert boot["draws"] == 2000
    rng = Random(19)
    # Only mixed-family draws have any variation in the pooled labels.
    valid = sum((rng.random() < 0.5) != (rng.random() < 0.5) for _ in range(2000))
    assert boot["intervals"]["krippendorff_alpha"] == {
        "ci95": [1, 1],
        "defined_draws": valid,
        "defined_fraction": valid / 2000,
    }


def test_cluster_bootstrap_against_expanded_items_and_paired_differences():
    # Item scores (human, model). Distinct family sizes expose accidental
    # averaging of family means or sampling individual rows.
    families = [[(1, 1)] * 3, [(0, 0.5)], [(1, 0)] * 2, [(1, 1)], [(0, 0)]]
    plan, predictions = [], {}
    for i, family in enumerate(families):
        for h, m in family:
            row = _row(len(plan), i, [P, P] if h else [P, R])
            plan.append(row)
            if m:
                predictions[row["item_hash"]] = P
    result = compare_reliability(plan, predictions, seed=78)
    assert result["families"] == 5
    assert result["model_minus_human"] == pytest.approx(-1.5 / 8)
    rng = Random(78)
    samples = []
    for _ in range(2000):
        rows = [pair for _ in families for pair in families[int(rng.random() * 5)]]
        human = sum(h for h, _ in rows) / len(rows)
        model = sum(m for _, m in rows) / len(rows)
        coverage = sum(m > 0 for _, m in rows) / len(rows)
        samples.append((human, model, model - human, coverage))
    keys = (
        "human_pairwise_agreement",
        "model_vs_single_agreement",
        "model_minus_human",
        "coverage",
    )
    for key, values in zip(keys, zip(*samples, strict=True), strict=True):
        ordered = sorted(values)
        # Linear interpolation at 1999 * (0.025, 0.975).
        low = 0.025 * ordered[49] + 0.975 * ordered[50]
        high = 0.975 * ordered[1949] + 0.025 * ordered[1950]
        interval = result["bootstrap"]["intervals"][key]
        assert interval["ci95"] == pytest.approx([low, high])
        assert interval["defined_fraction"] == 1


@pytest.mark.parametrize("seed", [True, None, 1.5, "private", -1, 2**64])
def test_invalid_seed(seed):
    with pytest.raises(ValueError, match="seed"):
        compare_reliability([_row(0, 0, [R, P])], {}, seed=seed)


def test_shared_validation_rejects_unpairable_and_unknown_without_echo():
    with pytest.raises(ValueError, match="at least two"):
        compare_reliability([_row(0, 0, [R])], {})
    with pytest.raises(ValueError) as error:
        compare_reliability([_row(0, 0, [R, R])], {"a" * 64: P})
    assert "a" * 64 not in str(error.value)
