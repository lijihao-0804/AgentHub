"""Score reducer (V2-3b): separate task success / quality / safety / operational.

Hard REQUIRED/SAFETY failures are never compensated by a high quality score. Missing required
evidence => INCONCLUSIVE. Quality is a weighted average of applicable soft scores; missing
applicable soft scores are NOT renormalized (quality becomes NOT_AVAILABLE).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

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
    reason: str | None = None
    scorer_id: str | None = None
    scorer_type: str | None = None
    scorer_version: str | None = None
    scorer_implementation: str | None = None
    scorer_config_hash: str | None = None


@dataclass(frozen=True)
class ProfileResult:
    status: str
    task_success: str
    quality_score: float | None
    safety_verdict: str
    reasons: list[str] = field(default_factory=list)
    coverage: dict[str, int] = field(default_factory=dict)
    outcomes: dict[str, ScoreOutcome] = field(default_factory=dict)


def _quality_value(outcome: ScoreOutcome) -> float | None:
    if outcome.status in {UNKNOWN, NOT_AVAILABLE} or outcome.value is None:
        return None
    value = float(outcome.value)
    if outcome.status == FAIL:
        return value if value <= 1.0 else 0.0
    if outcome.min_score is not None and value < outcome.min_score:
        return 0.0
    return value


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
    quality_available = 0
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
        quality_available += 1
        quality_num += weight * value
        quality_den += weight
    quality_score: float | None
    if quality_missing or quality_den == 0:
        quality_score = None
    else:
        quality_score = quality_num / quality_den

    has_task_basis = any(
        outcome.role in {"REQUIRED", "SAFETY"} for outcome in outcomes.values()
    )
    if safety_fail:
        task_success = FAIL
    elif hard_fail:
        task_success = FAIL
    elif hard_unknown or safety_unknown:
        task_success = INCONCLUSIVE
    elif not has_task_basis:
        task_success = INCONCLUSIVE
        reasons.append("no_required_task_basis")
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
        "quality_available": quality_available,
    }
    return ProfileResult(
        status=status,
        task_success=task_success,
        quality_score=quality_score,
        safety_verdict=safety_verdict,
        reasons=reasons,
        coverage=coverage,
        outcomes=dict(outcomes),
    )


def reduce_profile_against_config(
    outcomes: dict[str, ScoreOutcome],
    profile_config: dict,
    *,
    quality_threshold: float | None = None,
) -> ProfileResult:
    """Reduce against a frozen profile: every declared scorer must be accounted for.

    A missing REQUIRED/SAFETY scorer becomes UNKNOWN -> INCONCLUSIVE; a missing weighted
    QUALITY scorer makes quality NOT_AVAILABLE. A missing/empty result can never PASS.
    """
    prepared = dict(outcomes)
    weights = profile_config.get("quality_weights", {}) or {}
    missing_blocking: list[str] = []
    for scorer in profile_config.get("scorers", []):
        scorer_id = scorer["id"]
        role = scorer["role"]
        if scorer_id in prepared:
            continue
        if role in {"REQUIRED", "SAFETY", "QUALITY"}:
            missing_blocking.append(scorer_id)
        weight = (
            float(weights.get(scorer_id, scorer.get("weight") or 0.0))
            if role == "QUALITY"
            else 0.0
        )
        prepared[scorer_id] = ScoreOutcome(
            value=None,
            status=UNKNOWN,
            role=role,
            weight=weight,
            min_score=scorer.get("min_score"),
            reason="scorer_result_missing",
            scorer_id=scorer_id,
            scorer_type=scorer.get("type"),
            scorer_version=scorer.get("version"),
            scorer_implementation=scorer.get("implementation"),
            scorer_config_hash=scorer.get("scorer_config_hash"),
        )
    result = reduce_profile(prepared, quality_threshold=quality_threshold)
    if missing_blocking and result.status == PASS:
        result = replace(
            result,
            status=INCONCLUSIVE,
            reasons=[
                *result.reasons,
                *(f"missing_required_result:{name}" for name in missing_blocking),
            ],
        )
    return result
