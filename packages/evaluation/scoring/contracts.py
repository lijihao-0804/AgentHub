"""Shared contracts for persisted scoring snapshots and per-trial results."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

SCORING_SNAPSHOT_SCHEMA_VERSION = "evaluation-scoring-snapshot-v1"
TRIAL_SNAPSHOT_SCHEMA_VERSION = 1
PER_TRIAL_SCORE_SCHEMA_VERSION = "per-trial-score-v1"


def score_result_projection(result: Any) -> dict[str, Any]:
    return {
        "schema_version": PER_TRIAL_SCORE_SCHEMA_VERSION,
        "status": result.status,
        "task_success": result.task_success,
        "quality_score": result.quality_score,
        "safety_verdict": result.safety_verdict,
        "reasons": list(result.reasons),
        "coverage": dict(result.coverage),
        "scorers": [
            {
                "scorer_id": outcome.scorer_id,
                "type": outcome.scorer_type,
                "version": outcome.scorer_version,
                "implementation": outcome.scorer_implementation,
                "scorer_config_hash": outcome.scorer_config_hash,
                "role": outcome.role,
                "status": outcome.status,
                "value": outcome.value,
                "weight": outcome.weight,
                "min_score": outcome.min_score,
                "reason": outcome.reason,
            }
            for outcome in result.outcomes.values()
        ],
    }


def trial_result_projection(
    *,
    case_result_id: str,
    dataset_item_id: str,
    variant_id: str,
    case_key: str,
    category: str,
    repetition_index: int,
    execution_status: str,
    execution_failure_code: str | None,
    score_result: Any | None,
) -> dict[str, Any]:
    score = score_result_projection(score_result) if score_result is not None else None
    return {
        "schema_version": PER_TRIAL_SCORE_SCHEMA_VERSION,
        "case_result_id": case_result_id,
        "dataset_item_id": dataset_item_id,
        "variant_id": variant_id,
        "case_key": case_key,
        "category": category,
        "repetition_index": repetition_index,
        "execution_status": execution_status,
        "execution_failure_code": execution_failure_code,
        "task_success": score["task_success"] if score is not None else "NOT_AVAILABLE",
        "status": score["status"] if score is not None else "NOT_AVAILABLE",
        "safety_verdict": score["safety_verdict"] if score is not None else "NOT_AVAILABLE",
        "quality_score": score["quality_score"] if score is not None else None,
        "reasons": score["reasons"] if score is not None else ["execution_not_scored"],
        "coverage": score["coverage"] if score is not None else {},
        "scorers": score["scorers"] if score is not None else [],
    }


def trial_snapshot_projection(trials: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": TRIAL_SNAPSHOT_SCHEMA_VERSION,
        "trials": [dict(trial) for trial in trials],
    }


__all__ = [
    "PER_TRIAL_SCORE_SCHEMA_VERSION",
    "SCORING_SNAPSHOT_SCHEMA_VERSION",
    "TRIAL_SNAPSHOT_SCHEMA_VERSION",
    "score_result_projection",
    "trial_result_projection",
    "trial_snapshot_projection",
]
