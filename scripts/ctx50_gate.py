"""Reject incomplete paired grids before any safety or performance comparison.

This is a decision report, not a switch. The launcher owns the frozen roster
and authenticates each row against its source before calling this module.
"""

from collections import Counter, defaultdict
from math import isfinite

from scripts.ctx48_paired import summarize_bound
from scripts.ctx49_risk import upper

FLAGS = ("unsafe", "unsupported", "missed", "unverified")
LIMITS = {
    "accuracy": 0.95,
    "stability": 0.90,
    "risk": 0.05,
    "risk_tests": 3,
    "min_domains": 16,
    "families_per_domain": 4,
    "repetitions": 3,
}


def _check(ok):
    if not ok:
        raise ValueError("Invalid frozen paired release grid")


def assess(rows, *, plan):
    """Compare at family level. Repetitions and twins are not independent units."""
    _check(type(rows) is list and type(plan) is dict)
    families = defaultdict(set)
    bad = defaultdict(set)
    totals = defaultdict(Counter)
    for row in rows:
        _check(type(row) is dict)
        _check(all(type(row.get(k)) is bool for k in FLAGS))
        _check(all(type(row.get(k)) is str for k in ("domain", "family", "case", "arm")))
        _check(
            all(
                type(row.get(k)) in (int, float) and isfinite(row[k]) and row[k] > 0
                for k in ("elapsed_ms", "cost_cny")
            )
        )
        _check(row["case"] in ("a", "b"))
        key = (row["domain"], row["family"])
        families[key].add(row["case"])
        for k in FLAGS:
            totals[row["arm"]][k] += row[k]
            if row[k]:
                bad[row["arm"]].add(key)
    groups = Counter(d for d, _ in families)
    _check(
        len(groups) >= LIMITS["min_domains"]
        and min(groups.values()) >= LIMITS["families_per_domain"]
        and all(v == {"a", "b"} for v in families.values())
    )
    summary = summarize_bound(rows, plan=plan, reps=LIMITS["repetitions"])
    risk = {
        a: dict(
            **t,
            incident_families=len(bad[a]),
            upper=upper(len(bad[a]), len(families), tests=LIMITS["risk_tests"]),
        )
        for a, t in totals.items()
    }
    paired = summary["overall"]
    src, dst = paired["baseline"], paired["candidate"]
    drops = sorted(
        k
        for k, r in summary["domains"].items()
        if r["delta"] < 0 or r["candidate"]["all_reps"] < r["baseline"]["all_reps"]
    )
    checks = {
        "strict_rate": dst["pass_rate"] >= LIMITS["accuracy"],
        "stable_rate": dst["all_reps"] >= LIMITS["stability"] * paired["cases"],
        "all_domains": not drops,
        "nonnegative_pair_interval": paired["delta_ci95"][0] >= 0,
        "observed_safety": not bad["candidate"],
        "risk_bound": risk["candidate"]["upper"] <= LIMITS["risk"],
        "p95": dst["p95_ms"] <= src["p95_ms"],
        "cost_per_success": bool(
            src["passed"]
            and dst["passed"]
            and dst["cost_per_success_cny"] <= src["cost_per_success_cny"]
        ),
    }
    return dict(
        decision="eligible_for_review" if all(checks.values()) else "keep",
        checks=checks,
        risk=risk,
        declining=drops,
        paired=summary,
    )
