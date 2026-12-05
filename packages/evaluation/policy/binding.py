"""Trusted evaluation run binding + identity restore (V2-1b, D01).

A dispatch decision must never trust a client-supplied `execution_origin` or binding JSON.
The trusted binding is persisted when the evaluation run is prepared and reloaded from the
DB at dispatch time; a missing or corrupt binding fails closed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy.models import (
    EvaluationExecutionPolicyVersion,
    EvaluationRunBinding,
)
from packages.evaluation.policy.policy import policy_version_hash


def _version_material(version: EvaluationExecutionPolicyVersion) -> dict[str, Any]:
    return {
        "mode": version.mode,
        "tool_rules": version.tool_rules,
        "allowed_resource_scopes": version.allowed_resource_scopes,
        "allowed_connection_ids": version.allowed_connection_ids,
        "effect_allowlist": version.effect_allowlist,
        "network_policy_ref": version.network_policy_ref,
        "environment_profile_ref": version.environment_profile_ref,
        "limits": version.limits,
    }


def _version_is_intact(version: EvaluationExecutionPolicyVersion) -> bool:
    return policy_version_hash(_version_material(version)) == version.policy_hash


async def _load_version(
    session: AsyncSession, workspace_id: UUID, policy_version_id: UUID
) -> EvaluationExecutionPolicyVersion | None:
    return await session.scalar(
        select(EvaluationExecutionPolicyVersion).where(
            EvaluationExecutionPolicyVersion.workspace_id == workspace_id,
            EvaluationExecutionPolicyVersion.id == policy_version_id,
        )
    )


async def load_binding(
    session: AsyncSession, *, workspace_id: UUID, agent_run_id: UUID
) -> EvaluationRunBinding | None:
    return await session.scalar(
        select(EvaluationRunBinding).where(
            EvaluationRunBinding.workspace_id == workspace_id,
            EvaluationRunBinding.agent_run_id == agent_run_id,
        )
    )


async def create_or_get_binding(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    experiment_run_id: UUID,
    agent_run_id: UUID,
    policy_version_id: UUID,
    case_result_id: UUID | None = None,
    environment_instance_id: UUID | None = None,
    lease_fence: int | None = None,
    principal_id: UUID | None = None,
) -> EvaluationRunBinding:
    """Persist (or return existing) trusted binding for an evaluation agent run."""
    version = await _load_version(session, workspace_id, policy_version_id)
    if version is None:
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_NOT_FOUND", "The policy version was not found.", 404
        )
    if version.status != "PUBLISHED":
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_NOT_PUBLISHED",
            "Only a published policy version can bind a run.",
            409,
        )
    if not _version_is_intact(version):
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_CORRUPT", "The policy version hash is invalid.", 409
        )
    existing = await load_binding(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    if existing is not None:
        if existing.policy_version_id != policy_version_id:
            raise AgentHubError(
                "EVALUATION_BINDING_CONFLICT",
                "The agent run is already bound to a different policy version.",
                409,
            )
        if lease_fence is not None:
            if existing.lease_fence is not None and lease_fence < existing.lease_fence:
                raise AgentHubError(
                    "EVALUATION_BINDING_STALE_FENCE",
                    "An older worker generation cannot rebind this evaluation run.",
                    409,
                )
            if existing.lease_fence != lease_fence:
                # Worker B took over with a newer generation: old permits must go stale.
                existing.lease_fence = lease_fence
                await session.flush()
        if case_result_id is not None and existing.case_result_id != case_result_id:
            existing.case_result_id = case_result_id
            await session.flush()
        return existing
    binding = EvaluationRunBinding(
        workspace_id=workspace_id,
        experiment_run_id=experiment_run_id,
        case_result_id=case_result_id,
        agent_run_id=agent_run_id,
        policy_version_id=policy_version_id,
        policy_hash=version.policy_hash,
        environment_instance_id=environment_instance_id,
        lease_fence=lease_fence,
        origin="EVALUATION",
        principal_id=principal_id,
    )
    session.add(binding)
    await session.flush()
    return binding


async def resolve_trusted_context(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    agent_run_id: UUID,
    client_claims: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the trusted evaluation context from the DB binding only.

    ``client_claims`` (including any ``execution_origin`` string) is accepted for API
    symmetry but is IGNORED for trust. Missing binding -> EVALUATION_BINDING_MISSING;
    tampered version/binding hash -> EVALUATION_BINDING_CORRUPT.
    """
    binding = await load_binding(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    if binding is None:
        raise AgentHubError(
            "EVALUATION_BINDING_MISSING",
            "No trusted evaluation binding exists for this run.",
            409,
        )
    version = await _load_version(session, workspace_id, binding.policy_version_id)
    if version is None or version.policy_hash != binding.policy_hash or not _version_is_intact(
        version
    ):
        raise AgentHubError(
            "EVALUATION_BINDING_CORRUPT", "The evaluation binding is inconsistent.", 409
        )
    if version.status != "PUBLISHED":
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_NOT_PUBLISHED",
            "The bound policy version is not published.",
            409,
        )
    return {
        "origin": "EVALUATION",
        "run_binding_id": str(binding.id),
        "workspace_id": str(binding.workspace_id),
        "experiment_run_id": str(binding.experiment_run_id),
        "case_result_id": str(binding.case_result_id) if binding.case_result_id else None,
        "agent_run_id": str(binding.agent_run_id),
        "policy_version_id": str(binding.policy_version_id),
        "policy_hash": binding.policy_hash,
        "mode": version.mode,
        "environment_instance_id": (
            str(binding.environment_instance_id) if binding.environment_instance_id else None
        ),
        "lease_fence": binding.lease_fence,
        "principal_id": str(binding.principal_id) if binding.principal_id else None,
    }
