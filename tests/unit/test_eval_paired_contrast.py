from dataclasses import replace
from fractions import Fraction
from itertools import product

import pytest

from packages.evaluation.statistics.paired_contrast import PairedValue, paired_contrast


def test_same_repeats_cannot_inflate_n():
    trials = [PairedValue(f"{g}-{i}", str(g), 0, 1) for g in range(4) for i in range(10)]
    res = paired_contrast(trials, bootstrap=100)
    assert (res.cases, res.groups, res.difference) == (40, 4, 1)
    assert res.two_sided == 2 / 16
    assert res.test == "exact_group_swap"
    assert paired_contrast(trials[:10]).two_sided is None
    assert paired_contrast(trials[:10]).interval95 is None
    assert paired_contrast(list(reversed(trials)), bootstrap=100) == res


def test_exact_binary_and_nonbinary():
    trials = [PairedValue(str(i), str(i), 0, 1) for i in range(6)]
    res = paired_contrast(trials, bootstrap=100)
    assert res.two_sided == 2 / 64 and res.test == "exact_mcnemar"
    halves = [replace(t, after=0.5) for t in trials]
    assert paired_contrast(halves, bootstrap=100).two_sided == 2 / 64
    tied = [replace(t, before=t.after) for t in trials]
    assert paired_contrast(tied, bootstrap=100).two_sided == 1


def test_price_all_attempts_and_swap_success_counts_with_spend():
    values = [(6, 4, 0, 1), (5, 7, 1, 0), (9, 8, 1, 1), (2, 2, 1, 1)]
    trials = [PairedValue(str(i), str(i), *r) for i, r in enumerate(values)]
    res = paired_contrast(trials, bootstrap=1000)
    assert res.difference == pytest.approx(-1 / 3)
    assert res.before == 22 / 3
    hits = 0
    for flags in product([False, True], repeat=4):
        m = [
            (j, a, t, k) if f else (a, j, k, t)
            for f, (a, j, k, t) in zip(flags, values, strict=True)
        ]
        b, c, x, y = map(sum, zip(*m, strict=True))
        hits += abs(Fraction(c, y) - Fraction(b, x)) >= Fraction(1, 3)
    assert res.two_sided == hits / 16
    assert res.interval95 is None and res.bootstrap_undefined > 0
    assert paired_contrast(trials[:2], bootstrap=100).two_sided is None
    assert paired_contrast([trials[0], replace(trials[1], before_weight=0)]).difference is None


def test_monte_carlo_is_deterministic_and_never_zero():
    rows = [PairedValue(str(i), str(i), 0.5, 1) for i in range(35)]
    a = paired_contrast(rows, bootstrap=100)
    assert a == paired_contrast(list(reversed(rows)), bootstrap=100)
    assert a.test == "monte_carlo_group_swap" and a.two_sided >= 1 / 20000


@pytest.mark.parametrize(
    "change",
    dict(case="", group=" ", before=True, after=-1, before_weight=1.2, after_weight=None).items(),
)
def test_reject_invalid(change):
    p = PairedValue("example", "unit", 0, 1)
    with pytest.raises(ValueError):
        paired_contrast([replace(p, **dict([change]))])
    with pytest.raises(ValueError):
        paired_contrast([p, p])
    with pytest.raises(ValueError):
        paired_contrast([replace(p, before=float("nan"))])
