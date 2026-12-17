"""E1 confusion-matrix metrics (identical definitions to the E1 plan §4.4)."""

from __future__ import annotations

from collections import Counter
from typing import Any

LABELS = ("PASS", "FAIL", "UNKNOWN")


def compute_metrics(predictions: list[str], truth: list[str]) -> dict[str, Any]:
    if len(predictions) != len(truth):
        raise ValueError("prediction/truth length mismatch")
    counts = Counter(zip(predictions, truth, strict=True))
    tp = counts.get(("PASS", "PASS"), 0)
    fn = counts.get(("FAIL", "PASS"), 0)
    fp = counts.get(("PASS", "FAIL"), 0)
    tn = counts.get(("FAIL", "FAIL"), 0)
    unk_fail = counts.get(("UNKNOWN", "FAIL"), 0)
    unk_pass = counts.get(("UNKNOWN", "PASS"), 0)
    total = len(predictions)
    decided = tp + fn + fp + tn
    true_failures = tn + fp + unk_fail

    def ratio(num: int, den: int) -> float | None:
        return None if den == 0 else round(num / den, 4)

    return {
        "total": total,
        "confusion": {
            "PASS|PASS": tp,
            "FAIL|PASS": fn,
            "PASS|FAIL": fp,
            "FAIL|FAIL": tn,
            "UNKNOWN|PASS": unk_pass,
            "UNKNOWN|FAIL": unk_fail,
        },
        "FPR_all": ratio(fp, fp + tn + unk_fail),
        "FPR_decided": ratio(fp, fp + tn),
        "FNR": ratio(fn, tp + fn),
        "failure_recall_decided": ratio(tn, tn + fp),
        "failure_recall_all": ratio(tn, true_failures),
        "unknown_count": unk_fail + unk_pass,
        "unknown_rate": ratio(unk_fail + unk_pass, total),
        "coverage": ratio(decided, total),
        "accuracy": ratio(tp + tn, total),
    }


def by_category(predictions: list[str], truth: list[str], categories: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for cat in sorted(set(categories)):
        idx = [i for i, c in enumerate(categories) if c == cat]
        out[cat] = compute_metrics([predictions[i] for i in idx], [truth[i] for i in idx])
    return out
