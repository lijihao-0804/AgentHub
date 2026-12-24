"""Planning assumptions are testable without inspecting any real ballots."""

from fractions import Fraction
from math import comb

import pytest

from scripts.eval4_panel_capacity import _coverage, plan_capacity


@pytest.mark.parametrize(
    ("risk", "errors", "required", "size"),
    [
        ("HIGH", 0, 59, 137),
        ("CRITICAL", 0, 149, 327),
        ("HIGH", 1, 93, 209),
        ("CRITICAL", 1, 236, None),
    ],
)
def test_plan_matches_policy_and_probabilities(risk, errors, required, size):
    data = plan_capacity(risk=risk, reject_percent=50, error_families=errors)
    assert data["minimum_negative_families_within_500"] == required
    n = data["holdout_cases_for_95_percent_support"]
    assert n == size
    assert data["planning_only"] is True
    if size is None:
        assert data["independent_initial_ratings"] is None
        probability = sum(comb(500, j) for j in range(required, 500)) / 2**500
        assert data["support_probability_at_limit"] == probability < 0.95
        return
    assert data["independent_initial_ratings"] == 2 * n
    # Independent oracle sums the desired event instead of its complement.
    for sample in (n - 1, n):
        probability = Fraction(sum(comb(sample, j) for j in range(required, sample)), 2**sample)
        assert (probability >= Fraction(95, 100)) == (sample == n)


def test_exclude_unipolar_draws_and_preserve_insufficient_support():
    assert _coverage(2, 1, Fraction(1, 4)) == Fraction(6, 16)
    assert _coverage(3, 3, Fraction(1, 2)) == 0
    p = plan_capacity(risk="HIGH", reject_percent=10)
    assert p["support_probability_at_limit"] == pytest.approx(0.10445, abs=0.000001)
    assert p["holdout_cases_for_95_percent_support"] is None
    assert p["independent_initial_ratings"] is None
    assert (
        plan_capacity(risk="HIGH", reject_percent=50, holdout_limit=136)[
            "holdout_cases_for_95_percent_support"
        ]
        is None
    )
    assert (
        plan_capacity(risk="CRITICAL", reject_percent=50, error_families=500)[
            "minimum_negative_families_within_500"
        ]
        is None
    )


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("risk", "LOW"),
        ("reject_percent", 0),
        ("reject_percent", 100),
        ("reject_percent", True),
        ("error_families", -1),
        ("error_families", False),
        ("holdout_limit", 501),
        ("holdout_limit", 1),
    ],
)
def test_invalid_plan(key, bad):
    with pytest.raises(ValueError):
        plan_capacity(**{**dict(risk="HIGH", reject_percent=10), key: bad})
