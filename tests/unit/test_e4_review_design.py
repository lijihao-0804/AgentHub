"""Exhaustive small finite populations. No external labels."""

import itertools
import math
from fractions import Fraction

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.calibration.audit_design import (
    _lower,
    audit_sample,
    design_hash,
    draw,
)


def test_equal_tail_exact_inversion_against_all_subsets():
    for size in range(1, 10):
        for count in range(1, size + 1):
            draws = list(itertools.combinations(range(size), count))
            for tails in (40, 80, 320):
                for hits in range(count + 1):
                    minimum = next(
                        total
                        for total in range(size + 1)
                        if tails * sum(sum(i < total for i in group) >= hits for group in draws)
                        >= len(draws)
                    )
                    assert _lower(size, count, hits, tails) == minimum
                for total in range(size + 1):
                    covered = 0
                    for subset in draws:
                        hits = sum(i < total for i in subset)
                        lo = _lower(size, count, hits, tails)
                        hi = size - _lower(size, count, count - hits, tails)
                        covered += lo <= total <= hi
                    assert covered * tails >= (tails - 2) * len(draws)


def test_no_failed_reviews_does_not_mean_no_failures():
    assert 1000 - _lower(1000, 10, 10, 40) > 200
    assert 0 < _lower(4096, 1024, 1024, 40) < 4096


def _frame():
    return {digest(["unit", i]): int(i >= 90) for i in range(100)}


def test_weighted_estimate_is_invariant_to_order_and_not_naive_mean():
    seed, frame = digest("public-after-freeze"), _frame()
    quotas = {0: 5, 1: 10}
    batch = draw(frame, quotas, seed=seed)
    assert draw(dict(reversed(frame.items())), {1: 10, 0: 5}, seed=seed) == batch
    observed = {key: frame[key] == 0 for key in batch.selected}
    report = audit_sample(frame, quotas, seed=seed, draw_hash=batch.draw_hash, observed=observed)
    assert report["selected"] == report["returned"] == 15
    assert [g["inclusion_probability"] for g in report["strata"]] == [5 / 90, 1]
    assert report["rate"] == 0.9 and report["unweighted_sample_rate"] == 1 / 3
    assert report["interval_95"][0] < 0.9 == report["interval_95"][1]
    assert not any(secret in str(report) for secret in [*frame, seed, batch.draw_hash])
    lost = next(k for k in batch.selected if frame[k] == 1)
    del observed[lost]
    skipped = audit_sample(frame, quotas, seed=seed, draw_hash=batch.draw_hash, observed=observed)
    assert skipped["rate"] is skipped["unweighted_sample_rate"] is None
    assert skipped["interval_95"][1] == 0.91
    empty = audit_sample(frame, quotas, seed=seed, draw_hash=batch.draw_hash, observed={})
    assert empty["count_interval_95"] == [0, 100]


def test_exact_census_and_partially_observed_census():
    frame = _frame()
    quotas, seed = {0: 90, 1: 10}, digest("census")
    batch = draw(frame, quotas, seed=seed)
    observed = {key: i % 2 == 0 for i, key in enumerate(batch.selected)}

    def evaluate():
        return audit_sample(frame, quotas, seed=seed, draw_hash=batch.draw_hash, observed=observed)

    assert evaluate()["count_interval_95"] == [50, 50]
    del observed[batch.selected[0]]
    del observed[batch.selected[1]]
    assert evaluate()["count_interval_95"] == [49, 51]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {0: 1},
        {0: 2, 1: 11},
        {1: 3, 0: False},
        {1: 3, 0: 1.0},
        {1: 3, 0: 0},
        {1: 1, 0: 1, 2: 1},
    ],
)
def test_infeasible_quotas(bad):
    with pytest.raises(ValueError):
        design_hash(_frame(), bad)


def test_tampering_and_cross_draw_reuse_fail_closed():
    frame, seed, quotas = _frame(), digest("seed"), {0: 5, 1: 2}
    d = draw(frame, quotas, seed=seed)
    foreign = next(iter(frame.keys() - set(d.selected)))
    for wrong in (
        {"seed": digest("new")},
        {"seed": "other"},
        {"draw_hash": d.design_hash},
        {"frame": {**frame, foreign: 1 - frame[foreign]}},
        {"quotas": {0: 6, 1: 2}},
        {"observed": {foreign: True}},
        {"observed": {d.selected[0]: 1}},
    ):
        args = dict(seed=seed, draw_hash=d.draw_hash, frame=frame, quotas=quotas, observed={})
        with pytest.raises(ValueError):
            audit_sample(**(args | wrong))
    for contamination in (
        {"free-form": 0},
        {foreign: True},
        {digest("unit"): 8},
        {digest("unit").upper(): 0},
        {digest(i): 0 for i in range(4097)},
    ):
        with pytest.raises(ValueError):
            design_hash(frame | contamination, quotas)


def test_small_quota_changes_raw_rate_even_without_selection_by_outcome():
    from scripts.eval4_audit_sample import design_moments

    # Every possible stratified sample, with positive inclusion for every member.
    first = (True, True, False, True, True)
    second = (False, False)
    estimates, raw = [], []
    for left in itertools.combinations(first, 1):
        for right in itertools.combinations(second, 2):
            estimates.append(sum(left) * Fraction(5, 7) + sum(right) * Fraction(1, 7))
            raw.append(Fraction(sum(left + right), 3))
    assert sum(estimates) / len(estimates) == Fraction(4, 7)
    assert sum(raw) / len(raw) == Fraction(4, 15)
    assert len(raw) == math.comb(5, 1) * math.comb(2, 2)
    outcomes = first + second
    quotas = {0: 1, 1: 2}
    frame = {i: int(i >= len(first)) for i in range(len(outcomes))}
    scores = design_moments(frame, quotas, dict(enumerate(outcomes)))
    for name, observed in (("weighted", estimates), ("naive", raw)):
        mean = sum(observed) / len(observed)
        assert scores[name]["expectation"] == pytest.approx(float(mean))
        for measure, center in (("standard_error", mean), ("rmse", Fraction(4, 7))):
            actual = math.sqrt(sum((v - center) ** 2 for v in observed) / len(observed))
            assert scores[name][measure] == pytest.approx(actual)
