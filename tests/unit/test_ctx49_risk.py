"""Independent checks of the family-level release statistic."""

from fractions import Fraction
from math import comb, fsum, nextafter

import pytest

from scripts.ctx49_risk import upper


def test_zero_and_all_failed():
    assert upper(0, 1) == pytest.approx(0.95)
    assert upper(0, 100) == pytest.approx(0.02951304960703993)
    assert upper(0, 10**18) == pytest.approx(2.995732273553991e-18, abs=0, rel=1e-14)
    assert upper(9, 9, tests=7) == 1.0


@pytest.mark.parametrize("alpha,tests", [(0.05, 1), (0.05, 7), (0.8, 1), (1e-25, 2)])
def test_binomial_inversion(alpha, tests):
    n = 101
    for k in (0, 1, 5, 39, 50, 78, 98, 100):
        p = upper(k, n, alpha=alpha, tests=tests)

        # Sum probabilities directly, bracketing the quantile even when it
        # rounds to 1.0. A relative error in p is misleading near that end.
        def cdf(x, k=k):
            return fsum(comb(n, j) * x**j * (1 - x) ** (n - j) for j in range(k + 1))

        tail = alpha / tests
        assert cdf(p) <= tail * (1 + 1e-12)
        assert cdf(nextafter(nextafter(nextafter(p, 0), 0), 0)) >= tail * (1 - 1e-12)


def test_large_balanced_and_rare():
    assert upper(500000, 1000000) == pytest.approx(0.500822926050523, abs=1e-12)
    assert upper(1, 1000000) == pytest.approx(4.743855638e-6, rel=1e-8)


def test_monotonic_and_bonferroni():
    bounds = [upper(k, 12) for k in range(13)]
    assert all(x < y for x, y in zip(bounds, bounds[1:], strict=False))
    for k in (0, 3, 11):
        assert upper(k, 13) < bounds[k] < upper(k, 12, tests=4)
        assert upper(k, 12, tests=4) == pytest.approx(upper(k, 12, alpha=0.0125))


@pytest.mark.parametrize(
    "k,n", [(-1, 1), (0, 0), (2, 1), (False, 1), (0, True), (1.0, 3), (1, 3.0)]
)
def test_invalid_counts(k, n):
    with pytest.raises(ValueError):
        upper(k, n)


@pytest.mark.parametrize("alpha", [0, 1, -0.1, 1.1, float("nan"), float("inf"), True, "0.05", None])
def test_invalid_alpha(alpha):
    with pytest.raises(ValueError):
        upper(0, 7, alpha=alpha)


@pytest.mark.parametrize("tests", [0, -2, False, 2.0, "2"])
def test_invalid_categories(tests):
    with pytest.raises(ValueError):
        upper(0, 7, tests=tests)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, 1.01])
def test_invalid_probability_blocks_release(monkeypatch, bad):
    monkeypatch.setattr("scripts.ctx49_risk._tail", lambda *args: bad)
    with pytest.raises(ArithmeticError):
        upper(2, 8)


def test_unrepresentable_tail_blocks_release():
    with pytest.raises(ArithmeticError):
        upper(1, 5, alpha=5e-324, tests=2)
    with pytest.raises(ValueError):
        upper(1, 2**53 + 1)
    with pytest.raises(ValueError):
        upper(1, 4, tests=2**53 + 1)


@pytest.mark.parametrize("alpha", [0.05, nextafter(1.0, 0.0), 5e-324])
def test_exact_rational_small_tails(alpha):
    # Compare against rational arithmetic, including when 1-alpha rounds to 1.
    for n in range(2, 10):
        for k in range(1, n):
            p = upper(k, n, alpha=alpha)
            lower = nextafter(nextafter(nextafter(p, 0), 0), 0)
            for x, feasible in ((p, True), (lower, False)):
                t = Fraction(x)
                cdf = sum(comb(n, j) * t**j * (1 - t) ** (n - j) for j in range(k + 1))
                assert (cdf <= Fraction(alpha)) == feasible


def test_million_trials_log_tail_and_scale_limit():
    # With one failure the CDF is (1-p)**(n-1) * (1+(n-1)*p).
    from math import log, log1p

    n = 1_000_000
    p = upper(1, n, alpha=5e-324)
    log_cdf = (n - 1) * log1p(-p) + log1p((n - 1) * p)
    assert log_cdf == pytest.approx(log(5e-324), abs=1e-12)
    with pytest.raises(ValueError):
        upper(1, n + 1)
