"""Paired CTX43 pass rates, using only completed, balanced outcome rows.

JSON schema ctx43.paired.v1: windows[str(window)] contains overall and
by_domain[domain]. Each block has families, small_sample, denominators,
baseline and candidate rates, and delta[metric] = {estimate, ci95, degenerate}.
Accuracy pools all attempts. all3/any3 count individual questions (one side)
passing every/any repetition. family_both counts both sides passing in the
same repetition, and family_all3 counts families passing all six attempts.
Rates and candidate-minus-baseline differences are fractions. Pointwise
percentile intervals are descriptive and do not establish release safety. A cohort
absent in its entirety cannot be detected without an external manifest.
"""

from collections import defaultdict
from random import Random
from statistics import quantiles

from packages.evaluation.statistics import DEFAULT_BOOTSTRAP_COUNT, DEFAULT_SEED

_FIELDS = {"family", "domain", "side", "window", "arm", "rep", "passed"}
_ARMS = ("baseline", "candidate")
_SIDES = ("a", "b")
_REPS = range(3)
_CELLS = {(arm, side, rep) for arm in _ARMS for side in _SIDES for rep in _REPS}
# Denominators per family. A question is one side of a family.
_UNITS = {"accuracy": 6, "all3": 2, "any3": 2, "family_both": 3, "family_all3": 1}
_SMALL = 10  # Reporting warning only, not a power or release threshold.


def _index(rows: list[dict]) -> tuple[dict, dict]:
    if type(rows) is not list or not rows:
        raise ValueError("expected a nonempty list of outcomes")
    domains = {}
    windows = defaultdict(dict)
    for i, row in enumerate(rows):
        if type(row) is not dict or row.keys() != _FIELDS:
            raise ValueError(f"invalid fields at row {i}")
        family, domain = row["family"], row["domain"]
        if any(type(s) is not str or not s or s != s.strip() for s in (family, domain)):
            raise ValueError(f"invalid family or domain at row {i}")
        if domains.setdefault(family, domain) != domain:
            raise ValueError(f"family changes domain at row {i}")
        window = row["window"]
        arm, side, rep = row["arm"], row["side"], row["rep"]
        if (
            type(window) is not int
            or window <= 0
            or type(arm) is not str
            or arm not in _ARMS
            or type(side) is not str
            or side not in _SIDES
            or type(rep) is not int
            or rep not in _REPS
            or type(row["passed"]) is not bool
        ):
            raise ValueError(f"invalid outcome at row {i}")
        cells = windows[window].setdefault(family, {})
        key = arm, side, rep
        if key in cells:
            raise ValueError(f"duplicate outcome at row {i}")
        cells[key] = row["passed"]
    for families in windows.values():
        if families.keys() != domains.keys() or any(c.keys() != _CELLS for c in families.values()):
            raise ValueError("incomplete window, family, side, arm or repetition")
    return windows, domains


def _counts(cells: dict, arm: str) -> tuple[int, ...]:
    a, b = ([cells[arm, side, r] for r in _REPS] for side in _SIDES)
    return (
        sum(a) + sum(b),
        all(a) + all(b),
        any(a) + any(b),
        sum(a[r] and b[r] for r in _REPS),
        int(all(a) and all(b)),
    )


def _block(strata: list[list[tuple]]) -> dict:
    n = sum(map(len, strata))
    sizes = {metric: n * units for metric, units in _UNITS.items()}
    block = {
        "families": n,
        "small_sample": any(len(group) < _SMALL for group in strata),
        "denominators": sizes,
    }
    totals = []
    for index, arm in enumerate(_ARMS):
        counts = [pair[index] for group in strata for pair in group]
        total = [sum(column) for column in zip(*counts, strict=True)]
        totals.append(total)
        block[arm] = {metric: total[j] / size for j, (metric, size) in enumerate(sizes.items())}

    # Subtract before drawing. Each vector keeps both arms, sides and repeats
    # together. Retain observed domain weights even for unequal stratum sizes.
    differences = [
        [tuple(y - x for x, y in zip(a, b, strict=True)) for a, b in group] for group in strata
    ]
    rng = Random(DEFAULT_SEED)
    draws = []
    for _ in range(DEFAULT_BOOTSTRAP_COUNT):
        sample = [rng.choice(group) for group in differences for _ in group]
        draws.append(tuple(map(sum, zip(*sample, strict=True))))

    block["delta"] = {}
    for j, (metric, size) in enumerate(sizes.items()):
        # Inclusive interpolation at 1/40 and 39/40, as in the baseline percentile.
        cuts = quantiles((draw[j] for draw in draws), n=40, method="inclusive")
        block["delta"][metric] = {
            "estimate": (totals[1][j] - totals[0][j]) / size,
            "ci95": [cuts[0] / size, cuts[-1] / size],
            "degenerate": cuts[0] == cuts[-1],
        }
    return block


def paired(rows: list[dict]) -> dict:
    """Require each observed family in every window with all 2 × 2 × 3 cells."""
    windows, domains = _index(rows)
    result = {}
    for window in sorted(windows):
        grouped = defaultdict(list)
        for family in sorted(domains):
            cells = windows[window][family]
            grouped[domains[family]].append(tuple(_counts(cells, arm) for arm in _ARMS))
        strata = {name: grouped[name] for name in sorted(grouped)}
        result[str(window)] = {
            "overall": _block(list(strata.values())),
            "by_domain": {name: _block([group]) for name, group in strata.items()},
        }
    return {
        "schema": "ctx43.paired.v1",
        "bootstrap": {
            "method": "domain_stratified_paired_family_percentile",
            "seed": DEFAULT_SEED,
            "draws": DEFAULT_BOOTSTRAP_COUNT,
            "confidence": 0.95,
            "contrast": "candidate - baseline",
            "small_sample": f"any included domain has <{_SMALL} families",
            "caution": "Descriptive only. Singleton strata cannot vary under resampling.",
        },
        "windows": result,
    }
