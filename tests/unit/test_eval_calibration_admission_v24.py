"""V2-4e/f unit: calibration admission gate + budget aggregation."""

from __future__ import annotations

from decimal import Decimal

from packages.evaluation.calibration import evaluate_admission
from packages.evaluation.scoring.budget import CostEntry, aggregate_budget


def test_admission_calibrated_when_thresholds_met() -> None:
    verdict = evaluate_admission({"cohen_kappa": 0.7, "macro_f1": 0.85, "error_pass_rate": 0.01})
    assert verdict["status"] == "CALIBRATED"


def test_admission_rejected_below_thresholds() -> None:
    verdict = evaluate_admission({"cohen_kappa": 0.4, "macro_f1": 0.5, "error_pass_rate": 0.2})
    assert verdict["status"] == "REJECTED"
    assert any("kappa_below_min" in r for r in verdict["reasons"])
    assert any("error_pass_rate_above_max" in r for r in verdict["reasons"])


def test_admission_rejects_missing_metrics() -> None:
    verdict = evaluate_admission({})
    assert verdict["status"] == "REJECTED"
    assert "missing_cohen_kappa" in verdict["reasons"]


def test_budget_unknown_not_zero() -> None:
    summary = aggregate_budget(
        [
            CostEntry("agent", Decimal("0.10"), currency="USD"),
            CostEntry("judge", Decimal("0.05"), currency="USD"),
            CostEntry("external_tool", None),
        ]
    )
    assert summary.totals["agent"] == Decimal("0.10")
    assert summary.totals["judge"] == Decimal("0.05")
    assert summary.unknown_categories == ["external_tool"]
    assert summary.total is None  # unknown cost -> total unknown, never 0


def test_budget_all_known_total() -> None:
    summary = aggregate_budget(
        [
            CostEntry("agent", 1.0, currency="USD"),
            CostEntry("judge", 0.5, latency_ms=120.0, currency="USD"),
        ]
    )
    assert summary.total == 1.5
    assert summary.latency_ms["judge"] == 120.0
