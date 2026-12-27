"""Explicit gate-controlled selection of a published AgentVersion."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.frozen import FrozenAgentSpec, verified_agent_spec
from packages.agent_runtime.models import (
    Agent,
    AgentReleaseTransition,
    AgentVersion,
    Tool,
    ToolRevision,
)
from packages.agent_runtime.release_contract import (
    QualifiedRelease,
    ReleaseEvidence,
    ReleaseQualificationPort,
    ReleaseVariant,
)
from packages.agent_runtime.runtime_service import AgentRunService
from packages.control_plane.rbac import MANAGE_RELEASE, WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.mcp.models import McpAuthType, McpConnection
from packages.model_gateway.egress import ProviderEgressError, normalize_provider_base_url
from packages.model_gateway.models import ProviderCredential
from packages.tools.runtime import PublishedToolResolver


@dataclass(frozen=True, slots=True)
class AgentReleaseState:
    active_version_id: UUID | None
    policy_id: UUID | None
    last_transition: AgentReleaseTransition | None


class AgentReleaseService:
    def __init__(self, *, release_qualification: ReleaseQualificationPort | None = None) -> None:
        self._release_qualification = release_qualification

    def _qualification(self) -> ReleaseQualificationPort:
        if self._release_qualification is None:
            raise AgentHubError(
                "AGENT_RELEASE_QUALIFICATION_UNAVAILABLE",
                "Release qualification is unavailable.",
                503,
            )
        return self._release_qualification

    @staticmethod
    def _verified_evidence(
        result: QualifiedRelease,
        *,
        workspace_id: UUID,
        policy_id: UUID,
        run_id: UUID,
        comparison_id: UUID,
        decision_id: UUID,
    ) -> ReleaseEvidence:
        evidence = result.evidence
        if (
            evidence.workspace_id != workspace_id
            or evidence.policy_id != policy_id
            or evidence.run_id != run_id
            or evidence.comparison_id != comparison_id
            or evidence.decision_id != decision_id
            or not re.fullmatch("[0-9a-f]{64}", evidence.assessment_hash or "")
            or not re.fullmatch("[0-9a-f]{64}", evidence.facts_hash or "")
            or result.binding_hash != evidence.binding_hash()
        ):
            raise AgentHubError(
                "AGENT_RELEASE_QUALIFICATION_MISMATCH",
                "The qualification does not match this activation.",
                409,
            )
        return evidence

    async def get_state(
        self, session: AsyncSession, context: WorkspaceExecutionContext, agent_id: UUID
    ) -> AgentReleaseState:
        self._require(context, WORKSPACE_READ)
        # A shared Agent row lock keeps the pointer and audit read on the same release.
        agent = await self._agent(session, context, agent_id, write=False)
        return await self._state(session, agent)

    async def enable(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        *,
        policy_id: UUID,
    ) -> AgentReleaseState:
        self._require(context, MANAGE_RELEASE)
        agent = await self._agent(session, context, agent_id, write=True)
        if agent.release_gate_policy_id is not None:
            if agent.release_gate_policy_id != policy_id:
                raise AgentHubError(
                    "AGENT_RELEASE_POLICY_CONFLICT", "This agent already has a release policy.", 409
                )
            return await self._state(session, agent)
        await self._qualification().require_policy(session, context, policy_id)
        version_id = await session.scalar(
            select(AgentVersion.id)
            .where(
                AgentVersion.workspace_id == agent.workspace_id, AgentVersion.agent_id == agent.id
            )
            .order_by(AgentVersion.version_number.desc())
            .limit(1)
        )
        if version_id is None:
            raise AgentHubError(
                "AGENT_VERSION_NOT_FOUND",
                "Publish a baseline version before enabling the gate.",
                409,
            )
        agent.active_version_id = version_id
        agent.release_gate_policy_id = policy_id
        await session.commit()
        return AgentReleaseState(version_id, policy_id, None)

    async def activate(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        *,
        operation_id: UUID,
        expected_active_version_id: UUID,
        candidate_version_id: UUID,
        run_id: UUID,
        comparison_id: UUID,
        decision_id: UUID,
        reason: str,
    ) -> AgentReleaseState:
        actor_id = self._actor(context)
        reason = self._reason(reason)
        agent = await self._agent(session, context, agent_id, write=True)
        request_hash = canonical_json_hash(
            {
                "kind": "ACTIVATE",
                "reason": reason,
                "expected_active_version_id": str(expected_active_version_id),
                "candidate_version_id": str(candidate_version_id),
                "run_id": str(run_id),
                "comparison_id": str(comparison_id),
                "decision_id": str(decision_id),
            }
        )
        if await self._replayed(session, agent, operation_id, actor_id, request_hash):
            return await self._state(session, agent)
        policy_id = self._check_baseline(agent, expected_active_version_id)
        if candidate_version_id == expected_active_version_id:
            raise AgentHubError("AGENT_RELEASE_UNCHANGED", "Select a different version.", 409)
        baseline = await self._version(session, agent, expected_active_version_id)
        candidate = await self._version(session, agent, candidate_version_id)
        result = await self._qualification().qualify(
            session,
            context,
            policy_id=policy_id,
            run_id=run_id,
            comparison_id=comparison_id,
            decision_id=decision_id,
        )
        evidence = self._verified_evidence(
            result,
            workspace_id=agent.workspace_id,
            policy_id=policy_id,
            run_id=run_id,
            comparison_id=comparison_id,
            decision_id=decision_id,
        )
        baseline_spec = await self._release_spec(session, baseline)
        candidate_spec = await self._release_spec(session, candidate)
        self._verify_variant(baseline, baseline_spec, evidence.baseline)
        self._verify_variant(candidate, candidate_spec, evidence.candidate)
        await self._check_dependencies(session, context, candidate, candidate_spec)
        return await self._transition(
            session,
            agent,
            operation_id=operation_id,
            request_hash=request_hash,
            actor_id=actor_id,
            expected_version_id=baseline.id,
            target_version_id=candidate.id,
            decision_id=evidence.decision_id,
            reason=reason,
        )

    async def rollback(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        *,
        operation_id: UUID,
        expected_active_version_id: UUID,
        reason: str,
    ) -> AgentReleaseState:
        actor_id = self._actor(context)
        reason = self._reason(reason)
        agent = await self._agent(session, context, agent_id, write=True)
        request_hash = canonical_json_hash(
            {
                "kind": "ROLLBACK",
                "reason": reason,
                "expected_active_version_id": str(expected_active_version_id),
            }
        )
        if await self._replayed(session, agent, operation_id, actor_id, request_hash):
            return await self._state(session, agent)
        self._check_baseline(agent, expected_active_version_id)
        latest = await self._latest(session, agent)
        if (
            latest is None
            or latest.kind != "ACTIVATE"
            or latest.to_version_id != expected_active_version_id
        ):
            raise AgentHubError(
                "AGENT_RELEASE_ROLLBACK_UNAVAILABLE",
                "No previous verified release is available.",
                409,
            )
        target = await self._version(session, agent, latest.from_version_id)
        target_spec = await self._release_spec(session, target)
        await self._check_dependencies(session, context, target, target_spec)
        return await self._transition(
            session,
            agent,
            operation_id=operation_id,
            request_hash=request_hash,
            actor_id=actor_id,
            expected_version_id=expected_active_version_id,
            target_version_id=target.id,
            decision_id=None,
            reason=reason,
        )

    @staticmethod
    async def _agent(
        session: AsyncSession, context: WorkspaceExecutionContext, agent_id: UUID, *, write: bool
    ) -> Agent:
        agent = await session.scalar(
            select(Agent)
            .where(Agent.workspace_id == UUID(context.workspace_id), Agent.id == agent_id)
            .with_for_update(read=not write)
            .execution_options(populate_existing=True)
        )
        if agent is None:
            raise AgentHubError("AGENT_NOT_FOUND", "The agent was not found.", 404)
        return agent

    @staticmethod
    async def _version(session: AsyncSession, agent: Agent, version_id: UUID) -> AgentVersion:
        version = await session.scalar(
            select(AgentVersion).where(
                AgentVersion.workspace_id == agent.workspace_id,
                AgentVersion.agent_id == agent.id,
                AgentVersion.id == version_id,
            )
        )
        if version is None:
            raise AgentHubError("AGENT_VERSION_NOT_FOUND", "The agent version was not found.", 404)
        return version

    @staticmethod
    def _verified_spec(version: AgentVersion) -> FrozenAgentSpec:
        return verified_agent_spec(version)

    @classmethod
    async def _release_spec(cls, session: AsyncSession, version: AgentVersion) -> FrozenAgentSpec:
        spec = cls._verified_spec(version)
        if version.spec_schema_version != 1 or not spec.knowledge_bindings:
            return spec
        try:
            snapshots = await KnowledgeSnapshotService().resolve_legacy_pins(
                session,
                version.workspace_id,
                [(ref.snapshot_id, ref.snapshot_hash) for ref in spec.knowledge_bindings],
            )
        except (AgentHubError, ValueError):
            raise AgentHubError(
                "AGENT_RELEASE_SNAPSHOT_MISMATCH", "Invalid published knowledge snapshot.", 409
            ) from None
        return replace(
            spec,
            knowledge_bindings=tuple(
                replace(ref, knowledge_base_id=row.knowledge_base_id)
                for ref, row in zip(spec.knowledge_bindings, snapshots, strict=True)
            ),
        )

    @staticmethod
    def _verify_variant(
        version: AgentVersion, spec: FrozenAgentSpec, variant: ReleaseVariant
    ) -> None:
        if (
            variant.agent_version_id != version.id
            or variant.resolved_spec_hash != version.resolved_spec_hash
        ):
            raise AgentHubError(
                "AGENT_RELEASE_VARIANT_MISMATCH",
                "The gate does not cover the requested baseline and candidate.",
                409,
            )
        expected = []
        for binding in spec.knowledge_bindings:
            if (
                binding.binding_mode != "PINNED"
                or binding.knowledge_base_id is None
                or binding.snapshot_id is None
                or binding.snapshot_hash is None
            ):
                raise AgentHubError(
                    "AGENT_RELEASE_KNOWLEDGE_NOT_PINNED",
                    "Gate-controlled releases require fixed knowledge snapshots.",
                    409,
                )
            expected.append(
                {
                    "knowledge_base_id": str(binding.knowledge_base_id),
                    "binding_mode": "PINNED",
                    "snapshot_id": str(binding.snapshot_id),
                    "snapshot_content_hash": binding.snapshot_hash,
                }
            )
        expected.sort(key=lambda item: (item["knowledge_base_id"], item["snapshot_id"]))
        if canonical_json_hash(expected) != variant.knowledge_hash:
            raise AgentHubError(
                "AGENT_RELEASE_SNAPSHOT_MISMATCH",
                "The gate does not cover the version's published knowledge snapshots.",
                409,
            )

    @staticmethod
    async def _check_dependencies(
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        version: AgentVersion,
        spec: FrozenAgentSpec,
    ) -> None:
        await AgentRunService._resolve_effective_snapshots(session, context, spec)
        await AgentRunService._resolve_effective_wiki_publications(session, context, spec)
        for profile in sorted(spec.model_plan.chain, key=lambda item: item.provider_credential_id):
            credential = (
                await session.execute(
                    select(ProviderCredential.id, ProviderCredential.base_url)
                    .where(
                        ProviderCredential.workspace_id == version.workspace_id,
                        ProviderCredential.id == profile.provider_credential_id,
                        ProviderCredential.provider == profile.provider,
                        ProviderCredential.enabled.is_(True),
                    )
                    .with_for_update(read=True)
                )
            ).one_or_none()
            if credential is None:
                raise _dependency_error()
            try:
                if (
                    profile.provider_egress is not None
                    and normalize_provider_base_url(credential.base_url)
                    != profile.provider_egress.base_url
                ):
                    raise _dependency_error()
            except ProviderEgressError:
                raise _dependency_error() from None
        tools = await PublishedToolResolver(session).list_definitions(
            workspace_id=version.workspace_id, agent_version_id=version.id
        )
        # MCP discovery and sync also lock the connection before its tools.
        # Acquire the entire connection set first, even for interleaved revisions.
        connection_ids = {
            item.mcp_connection_id for item in tools if item.mcp_connection_id is not None
        }
        if connection_ids:
            enabled_connections = await session.scalars(
                select(McpConnection.id)
                .where(
                    McpConnection.workspace_id == version.workspace_id,
                    McpConnection.id.in_(connection_ids),
                    McpConnection.enabled.is_(True),
                    (McpConnection.auth_type != McpAuthType.BEARER)
                    | McpConnection.secret_ciphertext.is_not(None),
                )
                .order_by(McpConnection.id)
                .with_for_update(read=True)
            )
            if set(enabled_connections) != connection_ids:
                raise _dependency_error()
        revision_ids = {item.revision_id for item in tools}
        if revision_ids:
            enabled_revisions = await session.scalars(
                select(ToolRevision.id)
                .select_from(Tool)
                .join(
                    ToolRevision,
                    (ToolRevision.workspace_id == Tool.workspace_id)
                    & (ToolRevision.tool_id == Tool.id),
                )
                .where(
                    Tool.workspace_id == version.workspace_id,
                    ToolRevision.id.in_(revision_ids),
                    Tool.enabled.is_(True),
                )
                .order_by(Tool.id, ToolRevision.id)
                .with_for_update(read=True, of=Tool)
            )
            if set(enabled_revisions) != revision_ids:
                raise _dependency_error()

    @staticmethod
    def _check_baseline(agent: Agent, expected_version: UUID) -> UUID:
        if agent.release_gate_policy_id is None:
            raise AgentHubError("AGENT_RELEASE_NOT_ENABLED", "Enable the release gate first.", 409)
        if agent.active_version_id != expected_version:
            raise AgentHubError(
                "AGENT_RELEASE_BASELINE_CHANGED", "The active version has changed. Reload it.", 409
            )
        return agent.release_gate_policy_id

    @staticmethod
    async def _latest(session: AsyncSession, agent: Agent) -> AgentReleaseTransition | None:
        return await session.scalar(
            select(AgentReleaseTransition)
            .where(
                AgentReleaseTransition.workspace_id == agent.workspace_id,
                AgentReleaseTransition.agent_id == agent.id,
            )
            .order_by(AgentReleaseTransition.sequence.desc())
            .limit(1)
        )

    async def _state(self, session: AsyncSession, agent: Agent) -> AgentReleaseState:
        return AgentReleaseState(
            agent.active_version_id,
            agent.release_gate_policy_id,
            await self._latest(session, agent),
        )

    @staticmethod
    async def _replayed(
        session: AsyncSession, agent: Agent, operation_id: UUID, actor_id: UUID, request_hash: str
    ) -> bool:
        existing = await session.scalar(
            select(AgentReleaseTransition).where(
                AgentReleaseTransition.workspace_id == agent.workspace_id,
                AgentReleaseTransition.agent_id == agent.id,
                AgentReleaseTransition.operation_id == operation_id,
            )
        )
        if existing is None:
            return False
        if existing.request_hash != request_hash or existing.actor_user_id != actor_id:
            raise AgentHubError(
                "AGENT_RELEASE_OPERATION_CONFLICT",
                "This operation was used for another change.",
                409,
            )
        return True

    async def _transition(
        self,
        session: AsyncSession,
        agent: Agent,
        *,
        operation_id: UUID,
        request_hash: str,
        actor_id: UUID,
        expected_version_id: UUID,
        target_version_id: UUID,
        decision_id: UUID | None,
        reason: str,
    ) -> AgentReleaseState:
        latest = await self._latest(session, agent)
        transition = AgentReleaseTransition(
            workspace_id=agent.workspace_id,
            agent_id=agent.id,
            operation_id=operation_id,
            sequence=1 if latest is None else latest.sequence + 1,
            kind="ROLLBACK" if decision_id is None else "ACTIVATE",
            from_version_id=expected_version_id,
            to_version_id=target_version_id,
            gate_decision_id=decision_id,
            actor_user_id=actor_id,
            reason=reason,
            request_hash=request_hash,
        )
        agent.active_version_id = target_version_id
        session.add(transition)
        await session.flush()
        state = AgentReleaseState(target_version_id, agent.release_gate_policy_id, transition)
        await session.commit()
        return state

    @staticmethod
    def _require(context: WorkspaceExecutionContext, permission: str) -> None:
        if permission not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @classmethod
    def _actor(cls, context: WorkspaceExecutionContext) -> UUID:
        cls._require(context, MANAGE_RELEASE)
        try:
            return UUID(str(context.user_id))
        except ValueError:
            raise AgentHubError(
                "AUTHENTICATION_REQUIRED", "Authentication is required.", 401
            ) from None

    @staticmethod
    def _reason(reason: str) -> str:
        reason = reason.strip()
        if not reason or len(reason) > 1000:
            raise AgentHubError("AGENT_RELEASE_REASON_INVALID", "Supply a release reason.", 422)
        return reason


def _dependency_error() -> AgentHubError:
    return AgentHubError(
        "AGENT_RELEASE_DEPENDENCY_UNAVAILABLE",
        "A published model or tool dependency is unavailable.",
        409,
    )
