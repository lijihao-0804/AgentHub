"""Read-only verification of a frozen evaluation-profile identity."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.models import EvaluationProfileVersion
from packages.evaluation.scoring.registry import (
    LEGACY_PROFILE_HASH_SCHEMA_VERSION,
    PROFILE_HASH_SCHEMA_VERSION,
    legacy_profile_config_hash,
    profile_config_hash,
    validate_evidence_requirements,
    validate_profile_config,
)


def verify_run_manifest(run: Any, experiment: Any) -> None:
    """Use the exact evaluator configuration frozen when this run was created."""
    from packages.evaluation.reproducibility import experiment_spec_hash

    if (
        experiment is None
        or not isinstance(experiment.spec_json, Mapping)
        or experiment_spec_hash(experiment.spec_json) != run.experiment_spec_hash
        or experiment.spec_hash != run.experiment_spec_hash
        or not isinstance(experiment.evaluator_manifest, Mapping)
        or canonical_json_hash(experiment.spec_json.get("evaluator_manifest"))
        != canonical_json_hash(experiment.evaluator_manifest)
    ):
        raise AgentHubError(
            "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
            "The evaluator manifest differs from the source run's frozen specification.",
            409,
        )


@dataclass(frozen=True)
class ScorerIdentity:
    id: str
    type: str
    version: str
    role: str
    implementation: str
    config_hash: str


@dataclass(frozen=True)
class VerifiedProfileIdentity:
    profile_version_id: str
    profile_hash: str
    hash_schema_version: str
    config: dict[str, Any]
    evidence_requirements: dict[str, Any]
    evidence_requirements_hash: str
    scorers: tuple[ScorerIdentity, ...]


def _profile_config(version: EvaluationProfileVersion) -> dict[str, Any]:
    return {
        "scorers": version.scorers,
        "quality_weights": version.quality_weights,
        "quality_threshold": version.quality_threshold,
        "missing_policy": version.missing_policy,
        "aggregation": version.aggregation,
    }


def verify_profile_identity(
    version: EvaluationProfileVersion,
    *,
    require_published: bool = True,
) -> VerifiedProfileIdentity:
    """Verify the persisted hash and resolve exact scorer implementations.

    This function is read-only. Legacy profiles keep their stored hash; callers receive the
    detected hash schema so they can decide whether that historical identity is executable.
    """

    if require_published and version.status != "PUBLISHED":
        raise AgentHubError(
            "EVALUATION_PROFILE_NOT_PUBLISHED",
            "Only a published evaluation profile can be executed or activated.",
            409,
        )
    raw_config = _profile_config(version)
    evidence_requirements = validate_evidence_requirements(version.evidence_requirements or {})
    v2_hash = profile_config_hash(raw_config, evidence_requirements)
    if version.profile_hash == v2_hash:
        hash_schema_version = PROFILE_HASH_SCHEMA_VERSION
    elif not evidence_requirements and version.profile_hash == legacy_profile_config_hash(
        raw_config
    ):
        hash_schema_version = LEGACY_PROFILE_HASH_SCHEMA_VERSION
    else:
        raise AgentHubError(
            "EVALUATION_PROFILE_INTEGRITY_ERROR",
            "The evaluation profile hash does not match its frozen execution configuration.",
            409,
        )

    normalized = validate_profile_config(raw_config)
    scorers = tuple(
        ScorerIdentity(
            id=scorer["id"],
            type=scorer["type"],
            version=scorer["version"],
            role=scorer["role"],
            implementation=scorer["implementation"],
            config_hash=canonical_json_hash(scorer),
        )
        for scorer in normalized["scorers"]
    )
    return VerifiedProfileIdentity(
        profile_version_id=str(version.id),
        profile_hash=version.profile_hash,
        hash_schema_version=hash_schema_version,
        config=normalized,
        evidence_requirements=evidence_requirements,
        evidence_requirements_hash=canonical_json_hash(evidence_requirements),
        scorers=scorers,
    )


__all__ = ["ScorerIdentity", "VerifiedProfileIdentity", "verify_profile_identity"]
