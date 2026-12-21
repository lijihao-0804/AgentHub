"""Judge calibration metrics (V2-4, D05). Pure, deterministic; no hosted service."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from math import comb, expm1, fsum, log


def agreement(labels_a: Sequence[str], labels_b: Sequence[str]) -> float | None:
    if not labels_a or len(labels_a) != len(labels_b):
        return None
    matches = sum(1 for a, b in zip(labels_a, labels_b, strict=True) if a == b)
    return matches / len(labels_a)


def cohen_kappa(labels_a: Sequence[str], labels_b: Sequence[str]) -> float | None:
    if not labels_a or len(labels_a) != len(labels_b):
        return None
    n = len(labels_a)
    observed = sum(1 for a, b in zip(labels_a, labels_b, strict=True) if a == b) / n
    count_a = Counter(labels_a)
    count_b = Counter(labels_b)
    expected = sum(
        (count_a[label] / n) * (count_b[label] / n) for label in set(count_a) | set(count_b)
    )
    if expected >= 1:
        # Degenerate single-class calibration set: chance agreement is already 100%,
        # so Cohen's kappa is undefined (must not report 1.0 and pass admission).
        return None
    return (observed - expected) / (1 - expected)


def _f1(tp: float, fp: float, fn: float) -> float:
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    return 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0


def macro_f1(y_true: Sequence[str], y_pred: Sequence[str]) -> float | None:
    if not y_true or len(y_true) != len(y_pred):
        return None
    labels = set(y_true) | set(y_pred)
    scores = []
    for label in labels:
        tp = sum(1 for t, p in zip(y_true, y_pred, strict=True) if t == label and p == label)
        fp = sum(1 for t, p in zip(y_true, y_pred, strict=True) if t != label and p == label)
        fn = sum(1 for t, p in zip(y_true, y_pred, strict=True) if t == label and p != label)
        scores.append(_f1(tp, fp, fn))
    return sum(scores) / len(scores) if scores else None


def error_pass_rate(
    human_labels: Sequence[str], judge_labels: Sequence[str], *, reject_label: str = "REJECT"
) -> float | None:
    """Critical error-pass rate: human says fail but judge passes."""
    rejected, passed_wrongly = _error_counts(human_labels, judge_labels, reject_label)
    return passed_wrongly / rejected if rejected else None


def _error_counts(
    human_labels: Sequence[str], judge_labels: Sequence[str], reject_label: str
) -> tuple[int, int]:
    rejected = 0
    passed_wrongly = 0
    for human, judge in zip(human_labels, judge_labels, strict=True):
        if human == reject_label:
            rejected += 1
            if judge != reject_label:
                passed_wrongly += 1
    return rejected, passed_wrongly


def _upper_95(n: int, errors: int) -> float | None:
    """One-sided Clopper-Pearson bound for a binary review set (at most 500 rows)."""
    if n == 0:
        return None
    if errors == n:
        return 1.0
    if errors == 0:
        return -expm1(log(0.05) / n)

    # Invert P_p(X <= errors) = .05. Keep the upper endpoint of the bracket.
    coefficients = [comb(n, i) for i in range(errors + 1)]
    lo, hi = 0.0, 1.0
    for _ in range(60):
        p = (lo + hi) / 2
        cdf = fsum(c * p**i * (1 - p) ** (n - i) for i, c in enumerate(coefficients))
        if cdf > 0.05:
            lo = p
        else:
            hi = p
    return hi


def error_pass_diagnostics(
    human_labels: Sequence[str], judge_labels: Sequence[str], *, limit: float
) -> dict[str, str | float | int | None]:
    """Describe precision under an IID model only. Never used for admission."""
    n, errors = _error_counts(human_labels, judge_labels, "REJECT")
    upper = _upper_95(n, errors)
    if upper is None or upper > limit:
        evidence = "INSUFFICIENT_SAMPLE"
        if n and errors / n > limit:
            evidence = "OBSERVED_RATE_ABOVE_LIMIT"
    else:
        evidence = "WITHIN_LIMIT_IF_IID"
    return {
        "reject_count": n,
        "error_pass_count": errors,
        "upper_95": upper,
        "method": "clopper_pearson_one_sided",
        "assumption": "IID_BERNOULLI_UNVERIFIED",
        "reference_limit": limit,
        "evidence": evidence,
    }
