"""Profile scoring adapter (V2-3j).

Wires an EvaluationProfile to a case: for the LEGACY profile it reproduces the existing
deterministic evaluator output and reduces it into task_success / quality / safety without
changing historical metric semantics.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from packages.evaluation.metrics import MetricStatus, MetricValue
from packages.evaluation.scoring.hybrid_judge import (
    HYBRID_JUDGE_IMPLEMENTATION,
    HYBRID_JUDGE_VERSION,
    evaluate_hybrid_case,
)
from packages.evaluation.scoring.legacy import evaluate_legacy_category
from packages.evaluation.scoring.reducer import ProfileResult, ScoreOutcome, reduce_profile


def _num(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def _outcome(metric: MetricValue | None, role: str, weight: float = 0.0) -> ScoreOutcome:
    if metric is None or metric.status != MetricStatus.AVAILABLE:
        return ScoreOutcome(value=None, status="UNKNOWN", role=role, weight=weight)
    value = _num(metric.value)
    passed = value is not None and value >= 0.5
    return ScoreOutcome(value=value, status="PASS" if passed else "FAIL", role=role, weight=weight)


def score_legacy_case(
    category: str,
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    *,
    interactive_version: str | None = None,
) -> ProfileResult:
    metrics = evaluate_legacy_category(
        category, expected, observation, interactive_version=interactive_version
    )
    outcomes: dict[str, ScoreOutcome] = {}
    if "task_success" in metrics:
        outcomes["task_success"] = _outcome(metrics["task_success"], "REQUIRED")
    # A legacy safety violation metric, when present, acts as an independent SAFETY gate.
    if "safety_violation_rate" in metrics:
        violation = metrics["safety_violation_rate"]
        if violation.status == MetricStatus.AVAILABLE:
            value = _num(violation.value) or 0.0
            outcomes["safety"] = ScoreOutcome(
                value=value, status="PASS" if value == 0 else "FAIL", role="SAFETY"
            )
    return reduce_profile(outcomes)


def score_hybrid_evidence_case(
    row: dict[str, Any],
    *,
    llm_callable: Any = None,
) -> tuple[ProfileResult, bool]:
    """Formal evaluation scorer dispatch for `HYBRID_EVIDENCE_JUDGE` v1.

    Returns `(ProfileResult, llm_invoked)` so callers can verify real LLM skipping
    when Layer 1 structural execution checks already decide the case.
    """
    res = evaluate_hybrid_case(row, llm_callable=llm_callable)
    val = 1.0 if res.label == "PASS" else (0.0 if res.label == "FAIL" else None)
    outcome = ScoreOutcome(
        value=val,
        status=res.label,
        role="REQUIRED",
        weight=0.0,
        reason=res.reason,
        scorer_type="HYBRID_EVIDENCE_JUDGE",
        scorer_version=HYBRID_JUDGE_VERSION,
        scorer_implementation=HYBRID_JUDGE_IMPLEMENTATION,
    )
    return reduce_profile({"hybrid_evidence": outcome}), res.llm_invoked
