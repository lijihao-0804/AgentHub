"""Plan independent expert workload before collecting any ballots.

One case per family. Independent draws with a common assumed terminal rejection
probability. No connection to a workspace or a model. No observed vote targets:
never append or select cases after seeing decisions to meet a threshold.
"""

import argparse
import json
from fractions import Fraction
from math import comb

from packages.evaluation.calibration.confidence import strict_policy
from packages.evaluation.calibration.metrics import _upper_95


def _minimum_negatives(policy, errors):
    lo, hi = policy["min_negative_families"] - 1, 501
    while hi - lo > 1:
        n = (hi + lo) // 2
        if n > errors and _upper_95(n, errors) <= policy["max_family_upper_95"]:
            hi = n
        else:
            lo = n
    return hi if hi <= 500 else None


def _coverage(n, k, p):
    """P(k <= rejected <= n-1) with exact rational weights."""
    if k is None or n <= k:
        return Fraction(0)
    a, b = p.numerator, p.denominator
    # Exclude all-negative draws: at least one final acceptance is necessary.
    return 1 - Fraction(sum(comb(n, i) * a**i * (b - a) ** (n - i) for i in range(k)) + a**n, b**n)


def plan_capacity(*, risk, reject_percent, error_families=0, holdout_limit=500):
    """Return planning numbers conditional on a sensitivity scenario, never admission.

    error_families is a fixed what-if count used solely to size the negative
    stratum. The probability below does not predict errors, agreement or approval.
    """
    if (
        type(reject_percent) is not int
        or not 0 < reject_percent < 100
        or type(error_families) is not int
        or not 0 <= error_families <= 500
        or type(holdout_limit) is not int
        or not 2 <= holdout_limit <= 500
    ):
        raise ValueError("Invalid capacity scenario")
    policy = strict_policy(risk, mode="strict-v2")
    k = _minimum_negatives(policy, error_families)
    p = Fraction(reject_percent, 100)
    lo, hi = 1, holdout_limit + 1
    while hi - lo > 1:
        n = (lo + hi) // 2
        if _coverage(n, k, p) >= Fraction(95, 100):
            hi = n
        else:
            lo = n
    cases = hi if hi <= holdout_limit else None
    return {
        "method": "strict-v2-support-planning-v1",
        "risk": risk,
        "assumed_reject_percent": reject_percent,
        "hypothetical_error_families": error_families,
        "minimum_negative_families_within_500": k,
        "holdout_limit": holdout_limit,
        "support_probability_at_limit": float(_coverage(holdout_limit, k, p)),
        "holdout_cases_for_95_percent_support": cases,
        "independent_initial_ratings": 2 * cases if cases is not None else None,
        "assumption": "IID_ONE_CASE_PER_FAMILY",
        "planning_only": True,
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--risk", choices=("HIGH", "CRITICAL"), required=True)
    cli.add_argument("--reject-percent", type=int, required=True)
    cli.add_argument("--error-families", type=int, default=0)
    cli.add_argument("--holdout-limit", type=int, default=500)
    try:
        result = plan_capacity(**vars(cli.parse_args()))
    except ValueError as exc:
        cli.error(str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
