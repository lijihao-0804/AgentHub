"""Evaluation scoring package (V2-3, D03)."""

from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.reducer import (
    FAIL,
    INCONCLUSIVE,
    PASS,
    ProfileResult,
    ScoreOutcome,
    reduce_profile,
)
from packages.evaluation.scoring.registry import (
    SCORER_ROLES,
    SCORER_TYPES,
    profile_config_hash,
    validate_profile_config,
    validate_scorer_spec,
)

__all__ = [
    "FAIL",
    "INCONCLUSIVE",
    "PASS",
    "EvaluationProfile",
    "EvaluationProfileVersion",
    "ProfileResult",
    "SCORER_ROLES",
    "SCORER_TYPES",
    "ScoreOutcome",
    "profile_config_hash",
    "reduce_profile",
    "validate_profile_config",
    "validate_scorer_spec",
]
