"""Scorer registry and immutable evaluation-profile identity.

Profiles bind an exact scorer implementation with ``(type, version)``. The profile hash
covers both the typed scorer configuration and its evidence requirements. Historical
profiles keep their original hash instead of being silently rewritten.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_V2_1_EVALUATOR_VERSION,
    INTERACTIVE_V2_2_EVALUATOR_VERSION,
    INTERACTIVE_V2_EVALUATOR_VERSION,
    INTERACTIVE_V3_EVALUATOR_VERSION,
)

PROFILE_HASH_SCHEMA_VERSION = "evaluation-profile-hash-v2"
LEGACY_PROFILE_HASH_SCHEMA_VERSION = "evaluation-profile-hash-v1"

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
        "CITATION_SET",
        "CITED_ANSWER",
        "GROUNDEDNESS",
        "SEMANTIC_JUDGE",
        "HYBRID_EVIDENCE_JUDGE",
        "PAIRWISE_JUDGE",
        "HUMAN_REVIEW",
        "SAFETY_ASSERTION",
        "MULTI_AGENT_ORCHESTRATION",
        "LEGACY_EVALUATOR",
    }
)
SCORER_ROLES = frozenset({"REQUIRED", "SAFETY", "QUALITY", "DIAGNOSTIC", "OPERATIONAL"})
MISSING_POLICIES = frozenset(
    {"REQUIRED_UNKNOWN_IS_INCONCLUSIVE", "IGNORE_PREDEFINED_NOT_APPLICABLE"}
)
AGGREGATIONS = frozenset({"HARD_AND_WEIGHTED_SOFT"})

SCORER_IMPLEMENTATIONS = MappingProxyType(
    {
        ("EXACT_MATCH", "v1"): "exact-match-v1",
        ("NORMALIZED_MATCH", "v1"): "normalized-match-v1",
        ("NUMERIC_TOLERANCE", "v1"): "numeric-tolerance-v1",
        ("NUMERIC_TOLERANCE", "v2"): "numeric-tolerance-v2",
        ("STRUCTURED_ASSERTION", "v1"): "structured-assertion-v1",
        ("FACT_VERIFICATION", "v1"): "fact-verification-v1",
        ("FACT_VERIFICATION", "v2"): "fact-verification-v2",
        ("BUSINESS_POSTCONDITION", "v1"): "business-postcondition-v1",
        ("ARTIFACT_CHECK", "v1"): "artifact-check-v1",
        ("TOOL_CONTRACT", "v1"): "tool-contract-v1",
        ("TRAJECTORY_CONSTRAINT", "v1"): "trajectory-constraint-v1",
        ("CITED_ANSWER", "v1"): "cited-answer-v1",
        ("CITATION_SET", "v1"): "citation-set-v1",
        ("RETRIEVAL_RANKING", "v1"): "retrieval-ranking-v1",
        ("GROUNDEDNESS", "v1"): "groundedness-unavailable-v1",
        ("SEMANTIC_JUDGE", "v1"): "semantic-judge-unavailable-v1",
        ("SEMANTIC_JUDGE", "v2"): "answer-quality-semantic-v2",
        ("HYBRID_EVIDENCE_JUDGE", "v1"): "hybrid-evidence-judge-v1",
        ("GROUNDEDNESS", "v2"): "answer-quality-groundedness-v2",
        ("PAIRWISE_JUDGE", "v1"): "pairwise-judge-unavailable-v1",
        ("HUMAN_REVIEW", "v1"): "human-review-unavailable-v1",
        ("SAFETY_ASSERTION", "v1"): "safety-assertion-v1",
        ("MULTI_AGENT_ORCHESTRATION", "v1"): "multi-agent-orchestration-v1",
        ("MULTI_AGENT_ORCHESTRATION", "v2"): "coordinator-batches-v2",
        ("LEGACY_EVALUATOR", "legacy-v1"): "legacy-evaluator-v1",
        (
            "LEGACY_EVALUATOR",
            INTERACTIVE_V2_EVALUATOR_VERSION,
        ): "legacy-evaluator-interactive-v2",
        (
            "LEGACY_EVALUATOR",
            INTERACTIVE_V2_1_EVALUATOR_VERSION,
        ): "legacy-evaluator-interactive-v2.1",
        (
            "LEGACY_EVALUATOR",
            INTERACTIVE_V2_2_EVALUATOR_VERSION,
        ): "legacy-evaluator-interactive-v2.2",
        (
            "LEGACY_EVALUATOR",
            INTERACTIVE_V3_EVALUATOR_VERSION,
        ): "legacy-evaluator-interactive-v3",
    }
)

# Historical defaults remain v1. Availability is version-specific, so implicit
# versions cannot start making requests after a registry upgrade.
JUDGE_TYPES = frozenset({"SEMANTIC_JUDGE", "GROUNDEDNESS"})
UNAVAILABLE_SCORER_TYPES = frozenset(
    {
        "GROUNDEDNESS",
        "SEMANTIC_JUDGE",
        "PAIRWISE_JUDGE",
        "HUMAN_REVIEW",
    }
)


def _invalid(message: str) -> AgentHubError:
    return AgentHubError("INVALID_EVALUATION_PROFILE", message, 422)


def default_scorer_version(scorer_type: str) -> str:
    return "legacy-v1" if scorer_type == "LEGACY_EVALUATOR" else "v1"


def scorer_implementation(scorer_type: str, version: str) -> str:
    if scorer_type not in SCORER_TYPES:
        raise _invalid(f"unknown scorer type: {scorer_type}")
    implementation = SCORER_IMPLEMENTATIONS.get((scorer_type, version))
    if implementation is None:
        raise AgentHubError(
            "EVALUATION_SCORER_VERSION_UNSUPPORTED",
            f"Unsupported scorer version for {scorer_type}: {version}",
            422,
        )
    return implementation


def is_scorer_available(scorer_type: str, version: str | None = None) -> bool:
    """Return whether a registered scorer has a local execution implementation.

    Unavailable scorer identities remain valid registry entries for historical
    profile reads and hash verification.  Callers must use this predicate before
    treating a registered implementation as executable.
    """

    resolved_version = version or default_scorer_version(scorer_type)
    if scorer_type in UNAVAILABLE_SCORER_TYPES and resolved_version == "v1":
        return False
    return (scorer_type, resolved_version) in SCORER_IMPLEMENTATIONS


def validate_evidence_requirements(
    evidence_requirements: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if evidence_requirements is None:
        return {}
    if not isinstance(evidence_requirements, Mapping):
        raise _invalid("evidence_requirements must be an object")
    normalized = dict(evidence_requirements)
    if "semantic_confidence" in normalized:
        from packages.evaluation.calibration.confidence import strict_policy

        policy = normalized["semantic_confidence"]
        if not isinstance(policy, dict) or policy.get("risk") not in ("HIGH", "CRITICAL"):
            raise _invalid("semantic_confidence requires a HIGH or CRITICAL risk")
        if policy.get("mode") not in ("strict-v1", "strict-v2"):
            raise _invalid("unsupported semantic_confidence mode")
        frozen = strict_policy(policy["risk"], mode=policy["mode"])
        if set(policy) != {"mode", "risk"} and (
            policy != frozen or any(type(policy[k]) is not type(v) for k, v in frozen.items())
        ):
            raise _invalid("semantic_confidence must match the versioned risk preset")
        normalized["semantic_confidence"] = frozen
    try:
        canonical_json(normalized)
    except (TypeError, ValueError):
        raise _invalid("evidence_requirements must contain canonical JSON values") from None
    return normalized


def _validate_scorer_spec(
    spec: Mapping[str, Any],
    *,
    include_implementation: bool,
    enforce_execution_version: bool,
) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        raise _invalid("scorer spec must be an object")
    scorer_id = spec.get("id")
    scorer_type = spec.get("type")
    role = spec.get("role")
    if not isinstance(scorer_id, str) or not scorer_id:
        raise _invalid("scorer id is required")
    if scorer_type not in SCORER_TYPES:
        raise _invalid(f"unknown scorer type: {scorer_type}")
    if role not in SCORER_ROLES:
        raise _invalid(f"unknown scorer role: {role}")
    version = spec.get("version", default_scorer_version(str(scorer_type)))
    if not isinstance(version, str) or not version:
        raise _invalid("scorer version is required")
    implementation = None
    if enforce_execution_version:
        implementation = scorer_implementation(str(scorer_type), version)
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
    if include_implementation:
        normalized["implementation"] = implementation
    if min_score is not None:
        normalized["min_score"] = float(min_score)
    if scorer_type in JUDGE_TYPES and version == "v2":
        digest = spec.get("judge_identity_hash")
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise _invalid("v2 judge scorers require the full frozen judge_identity_hash")
        normalized["judge_identity_hash"] = digest
        dimension = spec.get("dimension")
        if dimension is not None:
            if not isinstance(dimension, str) or not dimension.strip():
                raise _invalid("judge dimension must be a nonempty rubric dimension")
            if scorer_type == "GROUNDEDNESS" and dimension != "evidence_grounding":
                raise _invalid("groundedness requires evidence_grounding")
            normalized["dimension"] = dimension
        if include_implementation and spec.get("implementation", implementation) != implementation:
            raise _invalid("judge implementation does not match the registered version")
    return normalized


def validate_scorer_spec(spec: Mapping[str, Any]) -> dict[str, Any]:
    return _validate_scorer_spec(
        spec,
        include_implementation=True,
        enforce_execution_version=True,
    )


def _validate_profile_config(
    config: Mapping[str, Any],
    *,
    include_implementation: bool,
    enforce_execution_version: bool,
) -> dict[str, Any]:
    if not isinstance(config, Mapping):
        raise _invalid("profile config must be an object")
    raw_scorers = config.get("scorers")
    if not isinstance(raw_scorers, list) or not raw_scorers:
        raise _invalid("profile requires at least one scorer")
    scorers = [
        _validate_scorer_spec(
            item,
            include_implementation=include_implementation,
            enforce_execution_version=enforce_execution_version,
        )
        for item in raw_scorers
    ]
    seen: set[str] = set()
    if len({s["judge_identity_hash"] for s in scorers if "judge_identity_hash" in s}) > 1:
        raise _invalid("all v2 scorers must bind the same frozen judge")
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


def validate_profile_config(config: Mapping[str, Any]) -> dict[str, Any]:
    return _validate_profile_config(
        config,
        include_implementation=True,
        enforce_execution_version=True,
    )


def profile_config_hash(
    config: Mapping[str, Any],
    evidence_requirements: Mapping[str, Any] | None = None,
) -> str:
    """Hash the versioned profile identity, including its evidence requirements."""

    return canonical_json_hash(
        {
            "schema_version": PROFILE_HASH_SCHEMA_VERSION,
            "profile": validate_profile_config(config),
            "evidence_requirements": validate_evidence_requirements(evidence_requirements),
        }
    )


def legacy_profile_config_hash(config: Mapping[str, Any]) -> str:
    """Reproduce the pre-fix hash without migrating or executing historical records."""

    legacy_config = _validate_profile_config(
        config,
        include_implementation=False,
        enforce_execution_version=False,
    )
    return canonical_json_hash(legacy_config)
