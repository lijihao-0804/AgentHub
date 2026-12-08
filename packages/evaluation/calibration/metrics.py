"""Judge calibration metrics (V2-4, D05). Pure, deterministic; no hosted service."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence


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
    rejected = 0
    passed_wrongly = 0
    for human, judge in zip(human_labels, judge_labels, strict=True):
        if human == reject_label:
            rejected += 1
            if judge != reject_label:
                passed_wrongly += 1
    if rejected == 0:
        return None
    return passed_wrongly / rejected
