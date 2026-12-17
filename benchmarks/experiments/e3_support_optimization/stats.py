"""E3 paired statistics: Win/Loss/Tie, paired bootstrap CI, exact McNemar, pass^k."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence


def win_loss_tie(baseline: Sequence[int], candidate: Sequence[int]) -> dict[str, int]:
    if len(baseline) != len(candidate):
        raise ValueError("paired arrays must have equal length")
    w = sum(1 for a, b in zip(baseline, candidate, strict=True) if b == 1 and a == 0)
    loss = sum(1 for a, b in zip(baseline, candidate, strict=True) if b == 0 and a == 1)
    tie = len(baseline) - w - loss
    return {"win": w, "loss": loss, "tie": tie}


def paired_bootstrap_ci(
    baseline: Sequence[int], candidate: Sequence[int], *, n_boot: int = 2000, seed: int = 20261217
) -> dict[str, float]:
    """Percentile bootstrap CI for mean(candidate) - mean(baseline), resampling task pairs."""
    if len(baseline) != len(candidate) or not baseline:
        raise ValueError("paired arrays must be non-empty and equal length")
    rng = random.Random(seed)
    n = len(baseline)
    diffs = []
    for _ in range(n_boot):
        idx = [rng.randrange(n) for _ in range(n)]
        c = sum(candidate[i] for i in idx) / n
        b = sum(baseline[i] for i in idx) / n
        diffs.append(c - b)
    diffs.sort()
    lo = diffs[int(0.025 * n_boot)]
    hi = diffs[int(0.975 * n_boot) - 1]
    return {"delta": sum(candidate) / n - sum(baseline) / n, "ci_low": lo, "ci_high": hi}


def mcnemar_exact(baseline: Sequence[int], candidate: Sequence[int]) -> dict[str, float | int]:
    """Exact two-sided McNemar on discordant pairs (binomial, p=0.5)."""
    b01 = sum(1 for a, b in zip(baseline, candidate, strict=True) if a == 0 and b == 1)
    b10 = sum(1 for a, b in zip(baseline, candidate, strict=True) if a == 1 and b == 0)
    n = b01 + b10
    if n == 0:
        return {"b01": b01, "b10": b10, "p_value": 1.0}
    k = min(b01, b10)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2**n)
    return {"b01": b01, "b10": b10, "p_value": min(1.0, 2 * tail)}


def pass_hat_k(per_item_success: Sequence[Sequence[int]]) -> float:
    """pass^k = fraction of items where all k repeats succeeded."""
    if not per_item_success:
        return 0.0
    return sum(1 for row in per_item_success if all(row)) / len(per_item_success)


def pass_at_k(per_item_success: Sequence[Sequence[int]]) -> float:
    """pass@k = fraction of items with at least one success among k repeats."""
    if not per_item_success:
        return 0.0
    return sum(1 for row in per_item_success if any(row)) / len(per_item_success)


def cost_per_success(total_cost_cny: float, successes: int) -> float | None:
    return None if successes == 0 else round(total_cost_cny / successes, 6)
