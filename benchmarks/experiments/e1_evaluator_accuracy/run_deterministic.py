"""Run the deterministic E1 grader groups (C/D/E) over the frozen 500-record set."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from benchmarks.experiments.e1_evaluator_accuracy import build_controlled_set, graders, metrics

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e1"


def main() -> dict[str, Any]:
    records = build_controlled_set.build_dataset()
    truth = [r["oracle_label"] for r in records]
    cats = [r["fault_category"] for r in records]
    all_pred = graders.grade_all(records)

    out: dict[str, Any] = {"dataset": build_controlled_set.manifest(records), "groups": {}}
    for group in ("C", "D", "E"):
        pred = [p["label"] for p in all_pred[group]]
        out["groups"][group] = {
            "overall": metrics.compute_metrics(pred, truth),
            "by_category": metrics.by_category(pred, truth, cats),
        }
    # spot the per-category label distribution for the report
    out["prediction_summary"] = {
        group: dict(
            sorted(
                __import__("collections").Counter(p["label"] for p in all_pred[group]).items()
            )
        )
        for group in ("C", "D", "E")
    }

    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "deterministic_metrics.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    compact = [
        {"case_key": r["case_key"], "c": all_pred["C"][i]["label"],
         "d": all_pred["D"][i]["label"], "e": all_pred["E"][i]["label"]}
        for i, r in enumerate(records)
    ]
    (EVIDENCE / "deterministic_predictions.json").write_text(
        json.dumps(compact, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return out


if __name__ == "__main__":
    result = main()
    for group in ("C", "D", "E"):
        print(group, json.dumps(result["groups"][group]["overall"], ensure_ascii=False))
