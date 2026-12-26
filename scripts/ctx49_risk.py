"""One-sided exact binomial limits for a fixed evaluation plan.

Count each eligible, newly sampled family once per risk category. A family fails
if any applicable twin or repetition violates that category. Callers must check
completeness first: missing observations cannot be counted as clean families.
Coverage assumes independent Bernoulli families with a common risk. Synthetic
families do not establish population or production risk. Do not reuse this
bound after adaptive selection on the same families.

Clopper & Pearson (1934), Biometrika 26, 404–413.
https://doi.org/10.1093/biomet/26.4.404
"""

from decimal import Decimal, localcontext
from math import expm1, factorial, isfinite, log, nextafter

_MAX_TOTAL = 1_000_000
_HALF_LOG_TAU = Decimal("0.91893853320467274178032973640561763986139747")


def _log_factorial(n: int) -> Decimal:
    if n < 128:
        return Decimal(factorial(n)).ln()
    # Stirling series through n^-15. For n >= 128 the omitted term
    # is bounded by 43867 / (244188 * n**17) < 3e-37.
    x = Decimal(n)
    correction = Decimal(0)
    for num, den in (
        (-3617, 122400),
        (1, 156),
        (-691, 360360),
        (1, 1188),
        (-1, 1680),
        (1, 1260),
        (-1, 360),
        (1, 12),
    ):
        correction = Decimal(num) / den + correction / (x * x)
    return (x + Decimal("0.5")) * x.ln() - x + _HALF_LOG_TAU + correction / x


def _tail(n: int, k: int, p: Decimal, q: Decimal, log_choose: Decimal) -> Decimal:
    """Sum P(X <= k) downwards from k, with k <= n*p."""
    log_mass = log_choose + k * p.ln() + (n - k) * q.ln()
    # Even multiplying by n+1 cannot reach the smallest binary64
    # probability. Avoid Decimal underflow far from the root.
    if log_mass < -800:
        return Decimal(0)
    weight = total = Decimal(1)
    odds = q / p
    cutoff = Decimal("1e-36")
    for j in range(k, 0, -1):
        weight = weight * j * odds / (n - j + 1)
        total += weight
        # Ratios decrease, so all remaining weights together are <= j*weight.
        if weight < cutoff:
            break
    return log_mass.exp() * total


def _invert(k: int, n: int, alpha: float, tests: int) -> float:
    if n > _MAX_TOTAL or tests > 2**53:
        raise ValueError("Counts exceed supported binomial inversion limits")
    if alpha / tests == 0:
        raise ArithmeticError("Adjusted significance underflow")
    with localcontext() as ctx:
        ctx.prec = 44
        budget = Decimal.from_float(alpha) / tests
        choose = _log_factorial(n) - _log_factorial(k) - _log_factorial(n - k)
        # C(n,k+1) is the first term on the complementary side.
        reflected = choose + (Decimal(n - k) / (k + 1)).ln()
        lo, hi = 0.0, 1.0
        while lo < (mid := (lo + hi) / 2) < hi:
            p = Decimal.from_float(mid)
            q = 1 - p
            direct = n * p >= k
            if direct:
                prob = _tail(n, k, p, q, choose)
            else:
                prob = _tail(n, n - k - 1, q, p, reflected)
            if not 0 <= prob <= 1:
                raise ArithmeticError("Invalid binomial probability")
            feasible = prob <= budget if direct else prob >= 1 - budget
            if feasible:
                hi = mid
            else:
                lo = mid
        return hi


def upper(failures: int, total: int, *, alpha: float = 0.05, tests: int = 1) -> float:
    """Return the Clopper-Pearson upper limit, or raise to block release.

    Pass the same predeclared number of categories as tests on each call.
    Bonferroni gives simultaneous coverage of at least 1-alpha, even when
    categories overlap. It does not make repeated trials independent.
    """
    if any(type(x) is not int for x in (failures, total, tests)):
        raise ValueError("Expected integer family and category counts")
    if not 0 <= failures <= total or total == 0 or tests < 1:
        raise ValueError("Invalid family or category counts")
    if type(alpha) is not float or not 0 < alpha < 1:
        raise ValueError("Expected a significance level strictly between zero and one")
    if failures == total:
        return 1.0
    if failures == 0:
        # Avoid subtracting nearly equal numbers or underflowing alpha/tests.
        limit = -expm1((log(alpha) - log(tests)) / total)
    else:
        limit = _invert(failures, total, alpha, tests)
    if not isfinite(limit) or not 0 < limit <= 1:
        raise ArithmeticError("Invalid binomial upper limit")
    return nextafter(limit, 1.0)
