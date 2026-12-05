"""Scorer registry + EvaluationProfile configuration validation (V2-3a).

Deterministic, versioned scorer specs and immutable profile configs. No arbitrary code:
scorer types are a fixed allowlist; thresholds/weights are validated and frozen into a hash.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError

SCORER_TYPES = frozenset(
    {
        "EXACT_MATCH",
        "NORMALIZED_MATCH",
        "NUMERIC_TOLERANCE",
        "STRUCTURED_ASSERTION",
        "FACT_VERIFICATION",
        "BUSINESS_POSTCONDITION",
        "ARTIFACT_CHECK",
        "TOOL_CONTRACT",
        "TRAJECTORY_CONSTRAINT",
        "RETRIEVAL_RANKING",
        "GROUNDEDNESS",
        "SEMANTIC_JUDGE",
        "PAIRWISE_JUDGE",
        "HUMAN_REVIEW",
        "SAFETY_ASSERTION",
        "LEGACY_EVALUATOR",
    }
)
SCORER_ROLES = frozenset({"REQUIRED", "SAFETY", "QUALITY", "DIAGNOSTIC", "OPERATIONAL"})
MISSING_POLICIES = frozenset(
    {"REQUIRED_UNKNOWN_IS_INCONCLUSIVE", "IGNORE_PREDEFINED_NOT_APPLICABLE"}
)
AGGREGATIONS = frozenset({"HARD_AND_WEIGHTED_SOFT"})


def _invalid(message: str) -> AgentHubError:
    return AgentHubError("INVALID_EVALUATION_PROFILE", message, 422)


def validate_scorer_spec(spec: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        raise _invalid("scorer spec must be an object")
    scorer_id = spec.get("id")
    scorer_type = spec.get("type")
    version = spec.get("version", "v1")
    role = spec.get("role")
    if not isinstance(scorer_id, str) or not scorer_id:
        raise _invalid("scorer id is required")
    if scorer_type not in SCORER_TYPES:
        raise _invalid(f"unknown scorer type: {scorer_type}")
    if role not in SCORER_ROLES:
        raise _invalid(f"unknown scorer role: {role}")
    if not isinstance(version, str) or not version:
        raise _invalid("scorer version is required")
    min_score = spec.get("min_score")
    if min_score is not None and (
        isinstance(min_score, bool)
        or not isinstance(min_score, (int, float))
        or not math.isfinite(float(min_score))
        or not 0 <= float(min_score) <= 1
    ):
        raise _invalid("min_score must be a finite value in [0,1]")
    normalized = {
        "id": scorer_id,
        "type": scorer_type,
        "version": version,
        "role": role,
    }
    if min_score is not None:
        normalized["min_score"] = float(min_score)
    return normalized


def validate_profile_config(config: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(config, Mapping):
        raise _invalid("profile config must be an object")
    raw_scorers = config.get("scorers")
    if not isinstance(raw_scorers, list) or not raw_scorers:
        raise _invalid("profile requires at least one scorer")
    scorers = [validate_scorer_spec(item) for item in raw_scorers]
    seen: set[str] = set()
    for scorer in scorers:
        if scorer["id"] in seen:
            raise _invalid("duplicate scorer id")
        seen.add(scorer["id"])
    weights = config.get("quality_weights") or {}
    if not isinstance(weights, Mapping):
        raise _invalid("quality_weights must be an object")
    for key, value in weights.items():
        if key not in seen:
            raise _invalid(f"quality weight for unknown scorer: {key}")
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) < 0
        ):
            raise _invalid("quality weight must be a finite non-negative number")
    threshold = config.get("quality_threshold")
    if threshold is not None and (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(float(threshold))
        or not 0 <= float(threshold) <= 1
    ):
        raise _invalid("quality_threshold must be in [0,1]")
    missing_policy = config.get("missing_policy", "REQUIRED_UNKNOWN_IS_INCONCLUSIVE")
    if missing_policy not in MISSING_POLICIES:
        raise _invalid("unknown missing_policy")
    aggregation = config.get("aggregation", "HARD_AND_WEIGHTED_SOFT")
    if aggregation not in AGGREGATIONS:
        raise _invalid("unknown aggregation")
    normalized = {
        "scorers": scorers,
        "quality_weights": {k: float(v) for k, v in weights.items()},
        "missing_policy": missing_policy,
        "aggregation": aggregation,
    }
    if threshold is not None:
        normalized["quality_threshold"] = float(threshold)
    return normalized


def profile_config_hash(config: Mapping[str, Any]) -> str:
    return canonical_json_hash(validate_profile_config(config))
