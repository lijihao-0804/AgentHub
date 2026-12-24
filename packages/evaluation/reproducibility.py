"""Canonical M7-B reproducibility projections and hashes."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import execution_contract
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.interactive_semantics import NATIVE_INTERACTIVE_EVALUATOR_VERSIONS
from packages.evaluation.judge import (
    JUDGE_DISABLED_VERSION,
    JUDGE_MANIFEST_KEY,
    FrozenJudgeEnsemble,
    FrozenJudgeProfile,
    judge_ensemble_manifest_entry,
    judge_manifest_entry,
)
from packages.evaluation.models import EvaluationExperimentVariant, PricingSnapshot

EVALUATION_SCHEMA_VERSION = 1
CLOSED_EVIDENCE_MANIFEST_KEY = "closed-evidence-evaluator"
#: New experiments freeze the trajectory projection.  Manifests written before AE-1
#: keep their stored ``observation_schema_version`` (2) and their evaluator set, so
#: reading a historical experiment still produces exactly the metrics it produced.
OBSERVATION_SCHEMA_VERSION = 3
DEFAULT_EVALUATOR_VERSIONS: dict[str, str] = {
    JUDGE_MANIFEST_KEY: JUDGE_DISABLED_VERSION,
    "approval-evaluator": "v2",
    "citation-evaluator": "v2",
    "dataset-validator": "v1",
    "failure-evaluator": "v2",
    "interactive-evaluator": "v2",
    "prefix-regression-evaluator": "v2",
    "retrieval-evaluator": "v2",
    "tool-evaluator": "v2",
    "support-postcondition-evaluator": "support-postcondition-v1",
    "trajectory-evaluator": "trajectory-v1",
}


def default_evaluator_manifest(
    judge_profile: FrozenJudgeProfile | None = None,
    judge_ensemble: FrozenJudgeEnsemble | None = None,
    *,
    interactive_version: str = "v2",
    closed_evidence: bool = False,
    execution_outcomes: bool = False,
) -> dict[str, Any]:
    """Freeze the evaluator identities for one experiment.

    The judge, when one is configured, is frozen here alongside the deterministic
    evaluators: its provider/model/parameter projection is reduced to an evaluator
    version, so the experiment can never be re-scored by a different judge model
    without the manifest -- and every metric row derived from it -- changing.
    """
    if judge_profile is not None and judge_ensemble is not None:
        raise ValueError("use either judge_profile or judge_ensemble, not both")
    if interactive_version not in {"v2", *NATIVE_INTERACTIVE_EVALUATOR_VERSIONS}:
        raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
    # Pin optional scorers only for splits that actually need them. Existing
    # releases and budget attestations keep their exact historical key set.
    if type(closed_evidence) is not bool or type(execution_outcomes) is not bool:
        raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
    versions = dict(DEFAULT_EVALUATOR_VERSIONS)
    if closed_evidence:
        versions[CLOSED_EVIDENCE_MANIFEST_KEY] = CLOSED_EVIDENCE_V1
    if execution_outcomes:
        versions[execution_contract.MANIFEST_KEY] = execution_contract.VERSION
    versions["interactive-evaluator"] = interactive_version
    versions[JUDGE_MANIFEST_KEY] = (
        judge_ensemble_manifest_entry(judge_ensemble)
        if judge_ensemble is not None
        else judge_manifest_entry(judge_profile)
    )
    manifest: dict[str, Any] = {
        "evaluation_schema_version": EVALUATION_SCHEMA_VERSION,
        "observation_schema_version": OBSERVATION_SCHEMA_VERSION,
        "evaluator_versions": dict(sorted(versions.items())),
    }
    if judge_ensemble is not None:
        manifest["judge_ensemble"] = judge_ensemble.projection()
    elif judge_profile is not None:
        # The non-secret projection is kept beside the version so the worker can
        # rebuild exactly the judge the experiment was frozen with, instead of
        # re-resolving a profile that may have been edited since.  The key is
        # absent when there is no judge, so manifests written before the judge
        # existed -- and their hashes -- are untouched.
        manifest["judge_profile"] = judge_profile.projection()
    return manifest


def frozen_closed_evidence_version(manifest: Mapping[str, Any] | None) -> str | None:
    """Never infer closed scoring from the generic citation evaluator on replay."""
    versions = manifest.get("evaluator_versions") if isinstance(manifest, Mapping) else None
    if not isinstance(versions, Mapping) or CLOSED_EVIDENCE_MANIFEST_KEY not in versions:
        return None
    if versions[CLOSED_EVIDENCE_MANIFEST_KEY] != CLOSED_EVIDENCE_V1:
        raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
    return CLOSED_EVIDENCE_V1


def frozen_judge_version(manifest: Mapping[str, Any] | None) -> str:
    versions = manifest.get("evaluator_versions") if isinstance(manifest, Mapping) else None
    if not isinstance(versions, Mapping):
        return JUDGE_DISABLED_VERSION
    return str(versions.get(JUDGE_MANIFEST_KEY, JUDGE_DISABLED_VERSION))


def normalize_knowledge_snapshots(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise AgentHubError(
            "EVALUATION_KNOWLEDGE_INVALID",
            "Effective knowledge snapshots are invalid.",
            422,
        )
    normalized: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_INVALID",
                "Effective knowledge snapshots are invalid.",
                422,
            )
        required = {"knowledge_base_id", "binding_mode", "snapshot_id", "snapshot_content_hash"}
        if set(item) != required or item["binding_mode"] not in {"PINNED", "LATEST"}:
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_INVALID",
                "Effective knowledge snapshots are invalid.",
                422,
            )
        if not all(isinstance(item[key], str) and item[key].strip() for key in required):
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_INVALID",
                "Effective knowledge snapshots are invalid.",
                422,
            )
        normalized.append(
            {
                "knowledge_base_id": item["knowledge_base_id"],
                "binding_mode": item["binding_mode"],
                "snapshot_id": item["snapshot_id"],
                "snapshot_content_hash": item["snapshot_content_hash"],
            }
        )
    return sorted(
        normalized,
        key=lambda item: (item["knowledge_base_id"], item["snapshot_id"], item["binding_mode"]),
    )


def normalize_wiki_publications(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise AgentHubError(
            "EVALUATION_KNOWLEDGE_INVALID",
            "Effective Wiki publications are invalid.",
            422,
        )
    normalized: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_INVALID",
                "Effective Wiki publications are invalid.",
                422,
            )
        required = {
            "knowledge_base_id",
            "binding_mode",
            "wiki_publication_id",
            "publication_hash",
        }
        if set(item) != required or item["binding_mode"] not in {"PINNED", "LATEST"}:
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_INVALID",
                "Effective Wiki publications are invalid.",
                422,
            )
        if not all(isinstance(item[key], str) and item[key].strip() for key in required):
            raise AgentHubError(
                "EVALUATION_KNOWLEDGE_INVALID",
                "Effective Wiki publications are invalid.",
                422,
            )
        normalized.append(
            {
                "knowledge_base_id": item["knowledge_base_id"],
                "binding_mode": item["binding_mode"],
                "wiki_publication_id": item["wiki_publication_id"],
                "publication_hash": item["publication_hash"],
            }
        )
    return sorted(
        normalized,
        key=lambda item: (item["knowledge_base_id"], item["wiki_publication_id"]),
    )


def pricing_snapshot_content_hash(snapshot: PricingSnapshot) -> str:
    return canonical_json_hash(
        {
            "name": snapshot.name,
            "provider": snapshot.provider,
            "model": snapshot.model,
            "currency": snapshot.currency,
            "input_price_per_1m": _decimal_text(snapshot.input_price_per_1m),
            "output_price_per_1m": _decimal_text(snapshot.output_price_per_1m),
            "cached_input_price_per_1m": (
                _decimal_text(snapshot.cached_input_price_per_1m)
                if snapshot.cached_input_price_per_1m is not None
                else None
            ),
            "effective_at": snapshot.effective_at.isoformat(),
            "source_note": snapshot.source_note,
        }
    )


def frozen_variant_projection(variant: EvaluationExperimentVariant) -> dict[str, Any]:
    """Project persisted inputs only. LATEST already identifies a frozen publication."""
    return {
        "agent_version_id": str(variant.agent_version_id),
        "resolved_spec_hash": variant.resolved_spec_hash,
        "effective_knowledge_snapshots": variant.effective_knowledge_snapshots,
        "pricing_snapshot_id": str(variant.pricing_snapshot_id),
        "pricing_snapshot_hash": variant.pricing_snapshot_hash,
        "variant_metadata": variant.variant_metadata,
        "effective_wiki_publications": variant.effective_wiki_publications,
    }


def variant_hash(
    *,
    agent_version_id: str,
    resolved_spec_hash: str,
    effective_knowledge_snapshots: list[dict[str, str]],
    pricing_snapshot_id: str,
    pricing_snapshot_hash: str,
    variant_metadata: Mapping[str, Any],
    effective_wiki_publications: list[dict[str, str]] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "agent_version_id": agent_version_id,
        "resolved_spec_hash": resolved_spec_hash,
        "effective_knowledge_snapshots": normalize_knowledge_snapshots(
            effective_knowledge_snapshots
        ),
        "pricing_snapshot_id": pricing_snapshot_id,
        "pricing_snapshot_hash": pricing_snapshot_hash,
        "variant_metadata": dict(variant_metadata),
    }
    wiki = normalize_wiki_publications(
        [] if effective_wiki_publications is None else effective_wiki_publications
    )
    # Present only when the variant actually binds a Wiki: every variant
    # created before Wiki binding existed keeps its exact previous hash.
    if wiki:
        payload["effective_wiki_publications"] = wiki
    return canonical_json_hash(payload)


def case_execution_key(run_id: UUID, variant_id: UUID, item_id: UUID, repetition_index: int) -> str:
    raw = f"{run_id}:{variant_id}:{item_id}:{repetition_index}".encode()
    return hashlib.sha256(raw).hexdigest()


def experiment_spec_hash(spec: Mapping[str, Any]) -> str:
    return canonical_json_hash(dict(spec))


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


__all__ = [
    "CLOSED_EVIDENCE_MANIFEST_KEY",
    "DEFAULT_EVALUATOR_VERSIONS",
    "EVALUATION_SCHEMA_VERSION",
    "OBSERVATION_SCHEMA_VERSION",
    "case_execution_key",
    "default_evaluator_manifest",
    "experiment_spec_hash",
    "frozen_closed_evidence_version",
    "frozen_judge_version",
    "frozen_variant_projection",
    "normalize_knowledge_snapshots",
    "normalize_wiki_publications",
    "pricing_snapshot_content_hash",
    "variant_hash",
]
