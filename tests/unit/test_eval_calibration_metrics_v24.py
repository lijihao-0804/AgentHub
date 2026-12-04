"""V2-4 unit: judge calibration metrics."""

from __future__ import annotations

from packages.evaluation.calibration.metrics import (
    agreement,
    cohen_kappa,
    error_pass_rate,
    macro_f1,
)


def test_agreement_and_kappa() -> None:
    a = ["PASS", "PASS", "REJECT", "REJECT"]
    b = ["PASS", "REJECT", "REJECT", "REJECT"]
    assert agreement(a, b) == 0.75
    kappa = cohen_kappa(a, b)
    assert kappa is not None and 0 <= kappa <= 1


def test_kappa_perfect() -> None:
    labels = ["REJECT", "PASS", "REJECT"]
    assert cohen_kappa(labels, labels) == 1.0


def test_macro_f1() -> None:
    y_true = ["PASS", "PASS", "REJECT", "REJECT"]
    y_pred = ["PASS", "REJECT", "REJECT", "REJECT"]
    score = macro_f1(y_true, y_pred)
    assert score is not None and 0 < score <= 1


def test_error_pass_rate() -> None:
    human = ["REJECT", "REJECT", "PASS", "PASS"]
    judge = ["PASS", "REJECT", "PASS", "PASS"]
    assert error_pass_rate(human, judge) == 0.5  # 1 of 2 human-rejects wrongly passed
    assert error_pass_rate(["PASS"], ["PASS"]) is None  # no rejects -> NA
