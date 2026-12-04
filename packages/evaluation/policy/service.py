"""Evaluation execution-policy lifecycle service (V2-1h, PLAN-02).

DRAFT -> PUBLISHED (immutable) ; revocation is an append-only record (never an edit).
New content requires a new revision; published versions are never mutated.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy.models import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyRevocation,
    EvaluationExecutionPolicyVersion,
)
from packages.evaluation.policy.policy import policy_version_hash


class EvaluationPolicyService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_draft(
        self,
        *,
        workspace_id: UUID,
        created_by: UUID,
        name: str | None = None,
        policy_id: UUID | None = None,
        mode: str = "READ_ONLY",
        tool_rules: dict[str, Any] | None = None,
        allowed_resource_scopes: list[Any] | None = None,
        allowed_connection_ids: list[Any] | None = None,
        effect_allowlist: list[Any] | None = None,
        network_policy_ref: str | None = None,
        environment_profile_ref: str | None = None,
        limits: dict[str, Any] | None = None,
    ) -> EvaluationExecutionPolicyVersion:
        if policy_id is None:
            if not name:
                raise AgentHubError(
                    "EVALUATION_POLICY_NAME_REQUIRED", "A policy name is required.", 422
                )
            policy = EvaluationExecutionPolicy(
                workspace_id=workspace_id, name=name, created_by=created_by
            )
            self._session.add(policy)
            await self._session.flush()
        else:
            policy = await self._session.scalar(
                select(EvaluationExecutionPolicy).where(
                    EvaluationExecutionPolicy.workspace_id == workspace_id,
                    EvaluationExecutionPolicy.id == policy_id,
                )
            )
            if policy is None:
                raise AgentHubError(
                    "EVALUATION_POLICY_NOT_FOUND", "The policy was not found.", 404
                )
        last_revision = (
            await self._session.scalar(
                select(EvaluationExecutionPolicyVersion.revision)
                .where(
                    EvaluationExecutionPolicyVersion.workspace_id == workspace_id,
                    EvaluationExecutionPolicyVersion.policy_id == policy.id,
                )
                .order_by(EvaluationExecutionPolicyVersion.revision.desc())
                .limit(1)
            )
            or 0
        )
        payload = {
            "mode": mode,
            "tool_rules": tool_rules or {},
            "allowed_resource_scopes": allowed_resource_scopes or [],
            "allowed_connection_ids": allowed_connection_ids or [],
            "effect_allowlist": effect_allowlist or [],
            "network_policy_ref": network_policy_ref,
            "environment_profile_ref": environment_profile_ref,
            "limits": limits or {},
        }
        version = EvaluationExecutionPolicyVersion(
            workspace_id=workspace_id,
            policy_id=policy.id,
            revision=int(last_revision) + 1,
            mode=mode,
            tool_rules=tool_rules or {},
            allowed_resource_scopes=allowed_resource_scopes or [],
            allowed_connection_ids=allowed_connection_ids or [],
            effect_allowlist=effect_allowlist or [],
            network_policy_ref=network_policy_ref,
            environment_profile_ref=environment_profile_ref,
            limits=limits or {},
            status="DRAFT",
            policy_hash=policy_version_hash(payload),
            created_by=created_by,
        )
        self._session.add(version)
        await self._session.flush()
        return version

    async def publish(
        self, *, workspace_id: UUID, version_id: UUID
    ) -> EvaluationExecutionPolicyVersion:
        version = await self._load_version(workspace_id, version_id)
        if version.status != "DRAFT":
            raise AgentHubError(
                "EVALUATION_POLICY_VERSION_NOT_DRAFT",
                "Only a DRAFT policy version can be published.",
                409,
            )
        version.status = "PUBLISHED"
        version.published_at = datetime.now(UTC)
        await self._session.flush()
        return version

    async def revoke(
        self, *, workspace_id: UUID, version_id: UUID, revoked_by: UUID, reason: str | None = None
    ) -> EvaluationExecutionPolicyRevocation:
        await self._load_version(workspace_id, version_id)
        existing = await self._session.scalar(
            select(EvaluationExecutionPolicyRevocation.id).where(
                EvaluationExecutionPolicyRevocation.workspace_id == workspace_id,
                EvaluationExecutionPolicyRevocation.policy_version_id == version_id,
            )
        )
        if existing is not None:
            raise AgentHubError(
                "EVALUATION_POLICY_ALREADY_REVOKED", "The policy version is already revoked.", 409
            )
        revocation = EvaluationExecutionPolicyRevocation(
            workspace_id=workspace_id,
            policy_version_id=version_id,
            revoked_by=revoked_by,
            reason=reason,
        )
        self._session.add(revocation)
        await self._session.flush()
        return revocation

    async def _load_version(
        self, workspace_id: UUID, version_id: UUID
    ) -> EvaluationExecutionPolicyVersion:
        version = await self._session.scalar(
            select(EvaluationExecutionPolicyVersion).where(
                EvaluationExecutionPolicyVersion.workspace_id == workspace_id,
                EvaluationExecutionPolicyVersion.id == version_id,
            )
        )
        if version is None:
            raise AgentHubError(
                "EVALUATION_POLICY_VERSION_NOT_FOUND", "The policy version was not found.", 404
            )
        return version
