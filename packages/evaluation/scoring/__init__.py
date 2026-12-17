"""Evaluation scoring package (V2-3, D03)."""

from packages.evaluation.scoring.identity import (
    ScorerIdentity,
    VerifiedProfileIdentity,
    verify_profile_identity,
)
from packages.evaluation.scoring.legacy import (
    evaluate_legacy_category,
    legacy_profile_config,
    validate_profile_interactive_manifest,
)
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.numeric import normalize_v2, numeric_match, parse_number
from packages.evaluation.scoring.profile_scoring import score_legacy_case
from packages.evaluation.scoring.reducer import (
    FAIL,
    INCONCLUSIVE,
    PASS,
    ProfileResult,
    ScoreOutcome,
    reduce_profile,
    reduce_profile_against_config,
)
from packages.evaluation.scoring.registry import (
    SCORER_IMPLEMENTATIONS,
    SCORER_ROLES,
    SCORER_TYPES,
    legacy_profile_config_hash,
    profile_config_hash,
    validate_evidence_requirements,
    validate_profile_config,
    validate_scorer_spec,
)
from packages.evaluation.scoring.retrieval import (
    BindingRanking,
    component_metrics,
    runtime_evidence_metrics,
)
from packages.evaluation.scoring.service import EvaluationProfileService
from packages.evaluation.scoring.templates import PROFILE_TEMPLATES, get_template

__all__ = [
    "PROFILE_TEMPLATES",
    "BindingRanking",
    "EvaluationProfileService",
    "component_metrics",
    "get_template",
    "runtime_evidence_metrics",
    "score_legacy_case",
    "evaluate_legacy_category",
    "legacy_profile_config",
    "validate_profile_interactive_manifest",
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
    "SCORER_IMPLEMENTATIONS",
    "SCORER_TYPES",
    "ScorerIdentity",
    "ScoreOutcome",
    "VerifiedProfileIdentity",
    "legacy_profile_config_hash",
    "profile_config_hash",
    "reduce_profile",
    "reduce_profile_against_config",
    "validate_evidence_requirements",
    "validate_profile_config",
    "validate_scorer_spec",
    "verify_profile_identity",
]
