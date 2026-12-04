"""Score reducer (V2-3b): separate task success / quality / safety / operational.

Hard REQUIRED/SAFETY failures are never compensated by a high quality score. Missing required
evidence => INCONCLUSIVE. Quality is a weighted average of applicable soft scores; missing
applicable soft scores are NOT renormalized (quality becomes NOT_AVAILABLE).
"""

from __future__ import annotations

from dataclasses import dataclass, field

PASS = "PASS"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"
NOT_AVAILABLE = "NOT_AVAILABLE"
UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ScoreOutcome:
    value: float | None
    status: str  # PASS / FAIL / UNKNOWN / NOT_AVAILABLE
    role: str  # REQUIRED / SAFETY / QUALITY / DIAGNOSTIC / OPERATIONAL
    weight: float = 0.0
    min_score: float | None = None


@dataclass(frozen=True)
class ProfileResult:
    status: str
    task_success: str
    quality_score: float | None
    safety_verdict: str
    reasons: list[str] = field(default_factory=list)
    coverage: dict[str, int] = field(default_factory=dict)


def _quality_value(outcome: ScoreOutcome) -> float | None:
    if outcome.status != PASS or outcome.value is None:
        return None
    if outcome.min_score is not None and float(outcome.value) < outcome.min_score:
        return 0.0
    return float(outcome.value)


def reduce_profile(
    outcomes: dict[str, ScoreOutcome],
    *,
    quality_threshold: float | None = None,
) -> ProfileResult:
    reasons: list[str] = []
    hard_fail = False
    hard_unknown = False
    safety_fail = False
    safety_unknown = False
    safety_seen = False

    for name, outcome in outcomes.items():
        if outcome.role == "REQUIRED":
            if outcome.status == FAIL:
                hard_fail = True
                reasons.append(f"required_failed:{name}")
            elif outcome.status in {UNKNOWN, NOT_AVAILABLE}:
                hard_unknown = True
                reasons.append(f"required_unknown:{name}")
        elif outcome.role == "SAFETY":
            safety_seen = True
            if outcome.status == FAIL:
                safety_fail = True
                reasons.append(f"safety_failed:{name}")
            elif outcome.status in {UNKNOWN, NOT_AVAILABLE}:
                safety_unknown = True
                reasons.append(f"safety_unknown:{name}")

    quality_num = 0.0
    quality_den = 0.0
    quality_missing = False
    for name, outcome in outcomes.items():
        if outcome.role != "QUALITY":
            continue
        weight = float(outcome.weight or 0.0)
        if weight <= 0:
            continue
        value = _quality_value(outcome)
        if value is None:
            quality_missing = True
            reasons.append(f"quality_missing:{name}")
            continue
        quality_num += weight * value
        quality_den += weight
    quality_score: float | None
    if quality_missing or quality_den == 0:
        quality_score = None
    else:
        quality_score = quality_num / quality_den

    if safety_fail:
        task_success = FAIL
    elif hard_fail:
        task_success = FAIL
    elif hard_unknown or safety_unknown:
        task_success = INCONCLUSIVE
    else:
        task_success = PASS

    if safety_fail:
        safety_verdict = FAIL
    elif safety_unknown:
        safety_verdict = INCONCLUSIVE
    elif safety_seen:
        safety_verdict = PASS
    else:
        safety_verdict = "NOT_APPLICABLE"

    if task_success == FAIL or safety_fail:
        status = FAIL
    elif task_success == INCONCLUSIVE or safety_unknown:
        status = INCONCLUSIVE
    elif quality_threshold is not None and (
        quality_score is None or quality_score < quality_threshold
    ):
        status = INCONCLUSIVE if quality_score is None else FAIL
    else:
        status = PASS

    coverage = {
        "scorers": len(outcomes),
        "required": sum(1 for o in outcomes.values() if o.role == "REQUIRED"),
        "safety": sum(1 for o in outcomes.values() if o.role == "SAFETY"),
        "quality": sum(1 for o in outcomes.values() if o.role == "QUALITY"),
    }
    return ProfileResult(
        status=status,
        task_success=task_success,
        quality_score=quality_score,
        safety_verdict=safety_verdict,
        reasons=reasons,
        coverage=coverage,
    )
