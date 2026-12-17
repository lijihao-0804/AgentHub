from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from benchmarks.experiments.e1_evaluator_accuracy import p1_01_e15_five_group as m

ROOT = Path(__file__).resolve().parents[2]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e15"


def _load():
    return (json.loads((EVID / "p1_01_detail_rows.json").read_text(encoding="utf-8")),
            json.loads((EVID / "p1_01_summary.json").read_text(encoding="utf-8")))


def test_detail_rows_complete_and_fields():
    rows, summary = _load()
    assert len(rows) == 180 and summary["n"] == 180
    for r in rows:
        for key in ("case_result_id", "oracle_v3_label", "pred_A", "pred_B", "pred_C",
                    "pred_D", "pred_E", "A_usage", "B_usage"):
            assert key in r
        assert set(r["A_usage"]) >= {"prompt_tokens", "completion_tokens", "latency_ms",
                                      "finish_reason"}
    assert summary["sample"]["oracle_label_counts"]["PASS"] + \
        summary["sample"]["oracle_label_counts"]["FAIL"] == 180


def test_summary_metrics_recomputed_from_detail():
    rows, summary = _load()
    for g in ("A", "B", "C", "D", "E"):
        got = m._metrics_from_detail(rows, g)
        for key in ("tp", "fn", "fp", "tn", "unknown", "coverage", "unknown_rate",
                    "fpr_all", "fpr_decided", "fnr", "failure_recall_all",
                    "failure_recall_decided"):
            assert summary[g][key] == got[key], (g, key, summary[g][key], got[key])


def test_cost_recomputed_from_detail():
    rows, summary = _load()
    pin = sum(r["A_usage"]["prompt_tokens"] + r["B_usage"]["prompt_tokens"] for r in rows)
    pout = sum(r["A_usage"]["completion_tokens"] + r["B_usage"]["completion_tokens"] for r in rows)
    expected = Decimal(pin) * Decimal(2) / 1_000_000 + Decimal(pout) * Decimal(8) / 1_000_000
    assert summary["tokens"]["prompt"] == pin
    assert summary["tokens"]["completion"] == pout
    assert Decimal(summary["cost_cny"]) == expected
    assert all(r["A_usage"]["finish_reason"] == "stop" for r in rows)
    assert all(r["B_usage"]["finish_reason"] == "stop" for r in rows)
