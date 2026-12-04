"""Evaluation calibration package (V2-4, D05)."""

from packages.evaluation.calibration.admission import DEFAULT_THRESHOLDS, evaluate_admission
from packages.evaluation.calibration.metrics import (
    agreement,
    cohen_kappa,
    error_pass_rate,
    macro_f1,
)
from packages.evaluation.calibration.models import JudgeCalibrationRun, RubricVersion
from packages.evaluation.calibration.service import CalibrationService

__all__ = [
    "DEFAULT_THRESHOLDS",
    "CalibrationService",
    "JudgeCalibrationRun",
    "RubricVersion",
    "agreement",
    "cohen_kappa",
    "error_pass_rate",
    "evaluate_admission",
    "macro_f1",
]
