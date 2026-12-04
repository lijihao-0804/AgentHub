"""Evaluation scoring package (V2-3, D03)."""

from packages.evaluation.scoring.legacy import evaluate_legacy_category, legacy_profile_config
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.numeric import normalize_v2, numeric_match, parse_number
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
from packages.evaluation.scoring.retrieval import BindingRanking, component_metrics

__all__ = [
    "BindingRanking",
    "component_metrics",
    "evaluate_legacy_category",
    "legacy_profile_config",
    "normalize_v2",
    "numeric_match",
    "parse_number",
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
