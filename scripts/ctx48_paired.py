"""Descriptive paired results for a complete, balanced repetition grid.

Case names are local to (domain, family). A slot is one case at one rep;
the estimand is candidate minus baseline with equal weight per slot. The
percentile interval resamples whole paired families within each domain,
keeping the original domain slot weights. It describes between-family
variation, not independent repetition noise. A singleton stratum is fixed.

all_reps and any_rep count cases. all_families counts families where every
case passed every repetition for that arm. both is the intersection across
arms. Latency includes failures and uses linear interpolation at (n-1)*p.
Cost per success charges all attempts and is undefined (None) at zero passes.
"""

from collections import defaultdict
from math import fsum, isfinite
from random import Random
from re import fullmatch

_ARMS = ("baseline", "candidate")
_SEED = 4804
_DRAWS = 4000


def _require(condition):
    if not condition:
        raise ValueError("Invalid paired measurement grid")


def _identity(row):
    _require(type(row) is dict)
    identity = []
    for field in ("domain", "family", "case"):
        value = row.get(field)
        _require(type(value) is str and value and value.strip() == value and value.isprintable())
        identity.append(value)
    return tuple(identity)


def _grid(rows, reps):
    _require(type(reps) is int and reps > 0 and type(rows) is list and rows)
    grid = defaultdict(dict)
    for r in rows:
        identity = _identity(r)
        _require(type(r.get("rep")) is int and 0 <= r["rep"] < reps)
        _require(type(r.get("arm")) is str and r["arm"] in _ARMS)
        _require(type(r.get("passed")) is bool)
        for field in ("elapsed_ms", "cost_cny"):
            value = r.get(field)
            _require(type(value) in (int, float) and 0 <= value and isfinite(value))
        cell = grid[identity]
        key = r["rep"], r["arm"]
        _require(key not in cell)
        cell[key] = r
    # The coordinate bounds and uniqueness make cardinality sufficient.
    _require(all(len(cell) == 2 * reps for cell in grid.values()))
    return grid


def _quantile(ordered, p):
    pos = (len(ordered) - 1) * p
    lo = int(pos)
    a, b = ordered[lo], ordered[min(lo + 1, len(ordered) - 1)]
    return a + (b - a) * (pos - lo)


def _interval(strata):
    # Each tuple holds the net paired gains and slot count of one family.
    # Draw the same family indices for both arms and all repeated measures.
    rng = Random(_SEED)
    totals = [0.0] * _DRAWS
    slots = 0
    for families in strata:
        size = len(families)
        weight = sum(n for _, n in families)
        slots += weight
        for i in range(_DRAWS):
            net = count = 0
            for _ in range(size):
                gain, n = families[rng.randrange(size)]
                net += gain
                count += n
            totals[i] += weight * (net / count)
    ordered = sorted(v / slots for v in totals)
    return [_quantile(ordered, p) for p in (0.025, 0.975)]


def _summary(grid, keys, reps):
    slots = len(keys) * reps
    families = defaultdict(list)
    for domain, family, case in keys:
        families[domain, family].append(grid[domain, family, case])
    strata = defaultdict(list)
    both = 0
    arm_results = {}
    for arm in _ARMS:
        observations = [grid[k][rep, arm] for k in keys for rep in range(reps)]
        times = sorted(r["elapsed_ms"] for r in observations)
        cost = fsum(r["cost_cny"] for r in observations)
        hits = [sum(grid[k][rep, arm]["passed"] for rep in range(reps)) for k in keys]
        passed = sum(hits)
        arm_results[arm] = {
            "passed": passed,
            "pass_rate": passed / slots,
            "all_reps": hits.count(reps),
            "any_rep": sum(n > 0 for n in hits),
            "all_families": 0,
            "median_ms": _quantile(times, 0.5),
            "p95_ms": _quantile(times, 0.95),
            "cost_cny": cost,
            "cost_per_success_cny": cost / passed if passed else None,
        }
    for (domain, _), cells in families.items():
        n = len(cells) * reps
        counts = [
            sum(cell[rep, arm]["passed"] for cell in cells for rep in range(reps)) for arm in _ARMS
        ]
        for arm, count in zip(_ARMS, counts, strict=True):
            arm_results[arm]["all_families"] += int(count == n)
        both += int(counts == [n, n])
        strata[domain].append((counts[1] - counts[0], n))
    gains = losses = 0
    for k in keys:
        for rep in range(reps):
            left, right = (grid[k][rep, arm]["passed"] for arm in _ARMS)
            gains += right and not left
            losses += left and not right
    return {
        "families": len(families),
        "cases": len(keys),
        "slots": slots,
        "both_all_families": both,
        **arm_results,
        "gained": gains,
        "lost": losses,
        "delta": (gains - losses) / slots,
        "delta_ci95": _interval(strata.values()),
    }


def summarize(rows, *, reps=3):
    """Return domain and pooled aggregates only. Reject partial or duplicate cells."""
    try:
        grid = _grid(rows, reps)
        keys = sorted(grid)
        by_domain = defaultdict(list)
        for k in keys:
            by_domain[k[0]].append(k)
        return {
            "reps": reps,
            "bootstrap": {"seed": _SEED, "draws": _DRAWS},
            "overall": _summary(grid, keys, reps),
            "domains": {d: _summary(grid, part, reps) for d, part in by_domain.items()},
        }
    except OverflowError:
        raise ValueError("Invalid paired measurement grid") from None


def summarize_bound(rows, *, plan, reps=3):
    """Check coverage against an independently trusted plan, then aggregate.

    The binding is supplied by the freezing process, not inferred from rows.
    Case coverage is checked separately from per-arm repetition completeness.
    """
    _require(type(plan) is dict and plan.keys() == {"binding", "cases"})
    binding = plan["binding"]
    _require(type(binding) is str and fullmatch("[0-9a-f]{64}", binding))
    cases = plan["cases"]
    _require(type(cases) is list and cases)
    expected = set()
    for item in cases:
        _require(type(item) is dict and item.keys() == {"domain", "family", "case"})
        identity = _identity(item)
        _require(identity not in expected)
        expected.add(identity)

    _require(type(reps) is int and reps > 0 and type(rows) is list)
    _require(len(rows) == len(expected) * len(_ARMS) * reps)
    observed = set()
    for row in rows:
        identity = _identity(row)
        _require(type(row.get("binding")) is str and row["binding"] == binding)
        _require(identity in expected)
        observed.add(identity)
    _require(observed == expected)
    return summarize(rows, reps=reps)
