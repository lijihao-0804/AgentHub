"""Paired comparisons when observations from the same source are dependent.

The estimand is a ratio of totals. For rates or macro scores pass 1 as each
denominator. For spend per success pass *all* spend and zero or one success.
Always swap or resample whole independent groups, never individual turns.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import product
from math import floor, isclose, isfinite
from random import Random

from packages.evaluation.statistics.methods import mcnemar_exact


@dataclass(frozen=True)
class PairedValue:
    case: str
    group: str
    before: float
    after: float
    before_weight: int = 1
    after_weight: int = 1


@dataclass(frozen=True)
class Contrast:
    cases: int
    groups: int
    before: float | None
    after: float | None
    difference: float | None
    interval95: tuple[float, float] | None
    two_sided: float | None
    test: str
    bootstrap_undefined: int = 0


def _totals(rows):
    b = c = x = y = 0
    for a, j, k, t in rows:
        b += a
        c += j
        x += k
        y += t
    return b, c, x, y


def _delta(rows):
    b, c, x, y = _totals(rows)
    return c / y - b / x if x and y else None


def _groups(pairs):
    identifiers = set()
    blocks = defaultdict(list)
    for p in pairs:
        if (
            not all(type(k) is str and k.strip() for k in (p.case, p.group))
            or p.case in identifiers
        ):
            raise ValueError("Expected a single pair per identified case")
        if not all(
            type(k) in (float, int) and 0 <= k <= 10**15 and isfinite(k)
            for k in (p.before, p.after)
        ):
            raise ValueError("Missing or invalid numerator")
        if not all(type(n) is int and 0 <= n <= 10**9 for n in (p.before_weight, p.after_weight)):
            raise ValueError("Missing or invalid denominator")
        identifiers.add(p.case)
        blocks[p.group].append((p.before, p.after, p.before_weight, p.after_weight))
    return [_totals(sorted(blocks[g])) for g in sorted(blocks)]


def _randomize(blocks, observed, seed):
    # Equal contributions never change either ratio. Drop them only from
    # the exchange mask, not from the denominators.
    changed = [(c - b, y - x) for b, c, x, y in blocks if b != c or x != y]
    b, c, x, y = _totals(blocks)
    if sum(min(u, v) for _, _, u, v in blocks) == 0:
        # Some assignments have no successes: there is no permutation
        # distribution of finite cost-per-success differences.
        return None, "undefined_permutation"
    if len(changed) <= 15:
        masks = product((0, 1), repeat=len(changed))
        hits = n = 0
        mode = "exact_group_swap"
    else:
        rng = Random(seed)
        masks = ((rng.getrandbits(1) for _ in changed) for _ in range(19999))
        hits = n = 1
        mode = "monte_carlo_group_swap"
    for mask in masks:
        d = w = 0
        for swap, (da, dw) in zip(mask, changed, strict=True):
            if swap:
                d += da
                w += dw
        score = abs((c - d) / (y - w) - (b + d) / (x + w))
        hits += score >= abs(observed) or isclose(
            score, abs(observed), rel_tol=1e-12, abs_tol=1e-15
        )
        n += 1
    return hits / n, mode


def paired_contrast(
    pairs: Sequence[PairedValue], *, seed: int = 20261228, bootstrap: int = 10000
) -> Contrast:
    """Compute candidate minus baseline. Never discard an undefined replicate.

    Requires a complete paired plan. The caller must decide how to represent
    missing outcomes before analysis, and must not impute unmetered costs.
    The unadjusted 95% interval uses a percentile cluster bootstrap. A lone
    cluster gives no inferential result. Swap tests assume exchangeability.
    """
    if (
        not pairs
        or type(seed) is not int
        or type(bootstrap) is not int
        or not 100 <= bootstrap <= 100000
    ):
        raise ValueError("Expected pairs, an integer seed and a bounded bootstrap")
    blocks = _groups(pairs)
    b, c, x, y = _totals(blocks)
    before = b / x if x else None
    after = c / y if y else None
    gap = _delta(blocks)
    args = (len(pairs), len(blocks), before, after, gap)
    if gap is None or len(blocks) == 1:
        return Contrast(*args, None, None, "unidentified")
    if len(blocks) == len(pairs) and all(
        a in (0, 1) and j in (0, 1) and k == t == 1 for a, j, k, t in blocks
    ):
        p = mcnemar_exact(sum(a > j for a, j, _, _ in blocks), sum(a < j for a, j, _, _ in blocks))
        test = "exact_mcnemar"
    else:
        p, test = _randomize(blocks, gap, seed)
    rng = Random(seed + 1)
    estimates = []
    for _ in range(bootstrap):
        effect = _delta(rng.choices(blocks, k=len(blocks)))
        if effect is not None:
            estimates.append(effect)
    if len(estimates) < bootstrap:
        return Contrast(*args, None, p, test, bootstrap - len(estimates))
    estimates.sort()
    return Contrast(
        *args,
        (estimates[floor(0.025 * (bootstrap - 1))], estimates[-1 - floor(0.025 * (bootstrap - 1))]),
        p,
        test,
    )
