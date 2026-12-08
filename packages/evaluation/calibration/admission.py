"""Judge calibration admission gate (V2-4f, D05).

A judge becomes admissible as a REQUIRED scorer only if it meets calibrated thresholds
(initial proposal: kappa>=0.6, macro-F1>=0.8, critical error-pass <= 0.05). Below threshold it
may be used DIAGNOSTIC only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

DEFAULT_THRESHOLDS = {
    "min_kappa": 0.6,
    "min_macro_f1": 0.8,
    "max_error_pass_rate": 0.05,
}


def evaluate_admission(
    metrics: Mapping[str, Any], thresholds: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    limits = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    reasons: list[str] = []
    kappa = metrics.get("cohen_kappa")
    macro = metrics.get("macro_f1")
    error_pass = metrics.get("error_pass_rate")
    if kappa is None:
        reasons.append("missing_cohen_kappa")
    elif float(kappa) < limits["min_kappa"]:
        reasons.append(f"kappa_below_min:{kappa}")
    if macro is None:
        reasons.append("missing_macro_f1")
    elif float(macro) < limits["min_macro_f1"]:
        reasons.append(f"macro_f1_below_min:{macro}")
    if error_pass is None:
        reasons.append("missing_error_pass_rate")
    elif float(error_pass) > limits["max_error_pass_rate"]:
        reasons.append(f"error_pass_rate_above_max:{error_pass}")
    return {
        "status": "CALIBRATED" if not reasons else "REJECTED",
        "reasons": reasons,
        "thresholds": limits,
    }
