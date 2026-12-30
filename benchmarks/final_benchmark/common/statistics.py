"""Reusable statistical helpers for paired benchmark evaluation."""

from __future__ import annotations

import math
import random
import statistics
from collections import Counter
from collections.abc import Sequence


def linear_percentile(values: Sequence[float], p: float) -> float:
    """Standard linear-interpolated percentile (exact `statistics.median` at p=0.5)."""
    s = sorted(values)
    if not s:
        return 0.0
    if p == 0.5:
        return round(statistics.median(s), 1)
    idx = p * (len(s) - 1)
    lo = int(idx)
    hi = min(len(s) - 1, lo + 1)
    return round(s[lo] + (s[hi] - s[lo]) * (idx - lo), 1)


def paired_bootstrap_ci(
    deltas: Sequence[float],
    *,
    n_boot: int = 2000,
    seed: int = 42,
    scale: float = 100.0,
) -> tuple[float, float]:
    """Paired bootstrap 95% confidence interval for mean delta."""
    if not deltas:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(deltas)
    boots = sorted(
        sum(deltas[rng.randrange(n)] for _ in range(n)) / n * scale for _ in range(n_boot)
    )
    return round(boots[int(0.025 * n_boot)], 2), round(boots[int(0.975 * n_boot)], 2)


def zero_error_upper_bound(n: int, alpha: float = 0.05) -> float:
    """Exact one-sided (1-alpha) confidence upper bound when 0 errors occur in n trials."""
    if n <= 0:
        return 1.0
    return round(1.0 - alpha ** (1.0 / n), 5)


def wilson_ci95(successes: int, total: int) -> tuple[float, float]:
    """95% Wilson score confidence interval (percentage)."""
    if total <= 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = successes / total
    denom = 1.0 + z * z / total
    center = (p + z * z / (2.0 * total)) / denom
    half = z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * total)) / total) / denom
    return round(max(0.0, center - half) * 100, 2), round(min(1.0, center + half) * 100, 2)


def macro_f1_pct(golds: Sequence[str], preds: Sequence[str], labels: Sequence[str]) -> float:
    """Macro-averaged F1 score (percentage)."""
    cm = Counter(zip(golds, preds, strict=True))
    f1s = []
    for cls in labels:
        tp = cm[(cls, cls)]
        fp = sum(cm[(g, cls)] for g in labels if g != cls)
        fn = sum(cm[(cls, p)] for p in labels if p != cls)
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1s.append(2.0 * prec * rec / (prec + rec) if (prec + rec) else 0.0)
    return round(sum(f1s) / max(1, len(labels)) * 100, 2)
