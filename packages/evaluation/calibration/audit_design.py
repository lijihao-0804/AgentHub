"""Two-phase binary review of a fixed frame, diagnostic only.

Freeze one row per review opportunity and strata known *before* human labels.
Use a fresh independent seed only after recording the design digest. Keep the
draw with the coordinator. Reviewers need neither model predictions nor strata.
No sampling weights enter a calibration run or a scorer publication policy.
"""

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from math import comb

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.panel_agreement import _digest

_VERSION = "finite-review-v1"
_MAX_FRAME = 4096


@dataclass(frozen=True, slots=True)
class ReviewDraw:
    design_hash: str
    draw_hash: str
    selected: tuple[str, ...]


def _check_keys(values):
    if type(values) is not dict or any(key != _digest(key) for key in values):
        raise ValueError("Expected canonical opaque review keys")


def design_hash(frame: dict[str, int], quotas: dict[int, int]) -> str:
    """Bind the population and integer stratum quotas before revealing the seed."""
    _check_keys(frame)
    if not 1 <= len(frame) <= _MAX_FRAME or type(quotas) is not dict:
        raise ValueError("Invalid review population")
    if any(type(k) is not int or not 0 <= k < 8 for k in (*frame.values(), *quotas)):
        raise ValueError("Expected integer review strata 0..7")
    counts = Counter(frame.values())
    if counts.keys() != quotas.keys() or any(
        type(n) is not int or not 1 <= n <= counts[k] for k, n in quotas.items()
    ):
        raise ValueError("Every populated stratum needs a positive, feasible quota")
    return canonical_json_hash([_VERSION, frame, [[k, quotas[k]] for k in sorted(quotas)]])


def draw(frame: dict[str, int], quotas: dict[int, int], *, seed: str) -> ReviewDraw:
    """Reproducible uniform ranking within each stratum, independent of row order."""
    frozen = design_hash(frame, quotas)
    if seed != _digest(seed):
        raise ValueError("Expected a canonical draw seed")
    remaining = quotas.copy()
    selected = []
    ranking = sorted(frame, key=lambda k: (canonical_json_hash([_VERSION, seed, k]), k))
    for key in ranking:
        stratum = frame[key]
        if remaining[stratum]:
            selected.append(key)
            remaining[stratum] -= 1
    return ReviewDraw(frozen, canonical_json_hash([frozen, seed, selected]), tuple(selected))


def _lower(population: int, sample: int, hits: int, tails: int) -> int:
    """Smallest feasible total with P(X >= hits) >= 1/tails, no replacement."""
    lo, hi = hits, population - sample + hits
    if not hits or lo == hi:
        return lo
    denominator = comb(population, sample)
    while lo < hi:
        mid = (lo + hi) // 2
        # Every feasible mid admits hits. Sum successive hypergeometric masses
        # as integer counts; avoid subtracting nearly equal floating CDFs.
        term = comb(mid, hits) * comb(population - mid, sample - hits)
        tail = term
        for x in range(hits, min(mid, sample)):
            if tail * tails >= denominator:
                break
            term = (
                term * (mid - x) * (sample - x) // ((x + 1) * (population - mid - sample + x + 1))
            )
            tail += term
        if tail * tails >= denominator:
            hi = mid
        else:
            lo = mid + 1
    return lo


def audit_sample(
    frame: dict[str, int],
    quotas: dict[int, int],
    *,
    seed: str,
    draw_hash: str,
    observed: dict[str, bool],
) -> dict:
    """Estimate the finite assignment rate and a conservative 95% interval.

    Valid under precommitted stratified random sampling and fixed outcomes.
    With missing reviews bound every possible completion and withhold the point.
    The only public output is aggregate. No reviewer or case identifiers.
    """
    assignment = draw(frame, quotas, seed=seed)
    _check_keys(observed)
    if assignment.draw_hash != draw_hash or not observed.keys() <= set(assignment.selected):
        raise ValueError("Review does not match the frozen draw")
    if any(type(outcome) is not bool for outcome in observed.values()):
        raise ValueError("Expected binary observations or explicit omission")
    populations = Counter(frame.values())
    counts = Counter(frame[k] for k in observed)
    positives = Counter(frame[k] for k, v in observed.items() if v)
    # Bonferroni over both tails of non-census strata. Census bounds are exact.
    tails = 40 * max(1, sum(populations[k] != n for k, n in quotas.items()))
    complete = len(assignment.selected) == len(observed)
    total = len(frame)
    lower = upper = 0
    weighted = Fraction()
    groups = []
    for group, sample in sorted(quotas.items()):
        size = populations[group]
        hits, returned = positives[group], counts[group]
        lower += _lower(size, sample, hits, tails)
        upper += size - _lower(size, sample, returned - hits, tails)
        weighted += Fraction(hits * size, sample * total)
        groups.append(
            {
                "group": group,
                "population": size,
                "selected": sample,
                "returned": returned,
                "positive": hits,
                "inclusion_probability": sample / size,
            }
        )
    return {
        "method": _VERSION,
        "population": total,
        "selected": len(assignment.selected),
        "returned": len(observed),
        "strata": groups,
        "rate": float(weighted) if complete else None,
        "unweighted_sample_rate": sum(positives.values()) / len(observed) if complete else None,
        "interval_95": [lower / total, upper / total],
        "count_interval_95": [lower, upper],
    }
