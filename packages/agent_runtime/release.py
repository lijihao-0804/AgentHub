"""Explicit gate-controlled selection of a published AgentVersion."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.frozen import FrozenAgentSpec, parse_frozen_agent_spec
from packages.agent_runtime.models import (
    Agent,
    AgentReleaseTransition,
    AgentVersion,
    Tool,
    ToolRevision,
)
from packages.agent_runtime.runtime_service import AgentRunService
from packages.control_plane.rbac import MANAGE_RELEASE, WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationExperimentVariant
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    EvaluationReleaseGateService,
)
from packages.evaluation.reproducibility import normalize_knowledge_snapshots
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
        await EvaluationReleaseGateService().get_policy(
            session, context=context, policy_id=policy_id
        )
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
        experiments = ExperimentService()
        run, exposure = await experiments.get_run(session, context=context, run_id=run_id)
        if (
            run.status != "SUCCEEDED"
            or run.split != "HOLDOUT"
            or run.purpose != "RELEASE_GATE"
            or exposure is None
        ):
            raise AgentHubError(
                "AGENT_RELEASE_HOLDOUT_REQUIRED",
                "A completed, recorded HOLDOUT release run is required.",
                409,
            )
        comparison = await EvaluationMetricsService().get_comparison(
            session, context=context, run_id=run_id, comparison_id=comparison_id
        )
        # Phase 3: activation requires the run to carry a frozen, intact runtime binding.
        if run.execution_policy_version_id is None:
            raise AgentHubError(
                "AGENT_RELEASE_POLICY_BINDING_REQUIRED",
                "The release run is not bound to a frozen execution policy.",
                409,
            )
        from packages.evaluation.policy.binding import _version_is_intact
        from packages.evaluation.policy.models import EvaluationExecutionPolicyVersion

        policy_version = await session.scalar(
            select(EvaluationExecutionPolicyVersion).where(
                EvaluationExecutionPolicyVersion.workspace_id == run.workspace_id,
                EvaluationExecutionPolicyVersion.id == run.execution_policy_version_id,
            )
        )
        if (
            policy_version is None
            or policy_version.status != "PUBLISHED"
            or not _version_is_intact(policy_version)
        ):
            raise AgentHubError(
                "AGENT_RELEASE_POLICY_BINDING_INVALID",
                "The frozen execution policy is missing, unpublished or tampered.",
                409,
            )
        if run.profile_version_id is not None:
            from packages.evaluation.scoring.identity import verify_profile_identity
            from packages.evaluation.scoring.models import EvaluationProfileVersion

            profile = await session.scalar(
                select(EvaluationProfileVersion).where(
                    EvaluationProfileVersion.workspace_id == run.workspace_id,
                    EvaluationProfileVersion.id == run.profile_version_id,
                )
            )
            if profile is None or profile.status != "PUBLISHED":
                raise AgentHubError(
                    "AGENT_RELEASE_PROFILE_BINDING_INVALID",
                    "The frozen evaluation profile is missing or unpublished.",
                    409,
                )
            identity = verify_profile_identity(profile)
            experiment = await experiments.get_experiment(
                session, context=context, experiment_id=run.experiment_id
            )
            runtime = (experiment.spec_json or {}).get("runtime")
            frozen_profile = runtime.get("profile") if isinstance(runtime, Mapping) else None
            if (
                not isinstance(frozen_profile, Mapping)
                or frozen_profile.get("version_id") != str(run.profile_version_id)
                or frozen_profile.get("profile_hash") != identity.profile_hash
            ):
                raise AgentHubError(
                    "AGENT_RELEASE_PROFILE_BINDING_INVALID",
                    "The assessment profile differs from the frozen experiment profile.",
                    409,
                )
        if run.environment_profile_version_id is not None:
            from packages.evaluation.env_registry import EvaluationEnvironmentProfile

            environment = await session.scalar(
                select(EvaluationEnvironmentProfile).where(
                    EvaluationEnvironmentProfile.workspace_id == run.workspace_id,
                    EvaluationEnvironmentProfile.id == run.environment_profile_version_id,
                )
            )
            if environment is None or environment.status != "PUBLISHED":
                raise AgentHubError(
                    "AGENT_RELEASE_ENV_BINDING_INVALID",
                    "The frozen environment profile is missing or unpublished.",
                    409,
                )
        gates = EvaluationReleaseGateService()
        decision = await gates.get_decision(
            session,
            context=context,
            run_id=run_id,
            comparison_id=comparison_id,
            policy_id=policy_id,
            lock_for_activation=True,
        )
        if decision.id != decision_id:
            raise AgentHubError(
                "AGENT_RELEASE_GATE_DECISION_CHANGED",
                "Read the latest gate decision for the configured policy and try again.",
                409,
            )
        if decision.status != "PASS":
            raise AgentHubError(
                "AGENT_RELEASE_GATE_NOT_PASSED", "The designated gate must pass.", 409
            )
        if (
            decision.evidence_assessment_id is None
            or not decision.evidence_assessment_hash
        ):
            raise AgentHubError(
                "AGENT_RELEASE_EVIDENCE_ASSESSMENT_REQUIRED",
                "The release decision is not bound to a verified evidence assessment.",
                409,
            )
        if decision.method_version != RELEASE_GATE_METHOD_VERSION:
            raise AgentHubError(
                "AGENT_RELEASE_GATE_METHOD_UNSUPPORTED",
                "Create a gate decision using the current release method.",
                409,
            )
        from packages.evaluation.evidence.service import EvidenceService

        policy = await gates.get_policy(session, context=context, policy_id=policy_id)
        facts_hash = await EvidenceService(session).require_release_evidence(
            run=run,
            assessment_id=decision.evidence_assessment_id,
            assessment_hash=decision.evidence_assessment_hash,
            policy=policy.policy_json,
        )
        if decision.scoring_run_id is not None:
            from packages.evaluation.history.models import EvaluationScoringRun

            scoring_run = await session.scalar(
                select(EvaluationScoringRun).where(
                    EvaluationScoringRun.workspace_id == run.workspace_id,
                    EvaluationScoringRun.id == decision.scoring_run_id,
                    EvaluationScoringRun.source_experiment_run_id == run.id,
                )
            )
            if (
                scoring_run is None
                or scoring_run.state != "COMPLETED"
                or scoring_run.evidence_snapshot_hash != facts_hash
                or (scoring_run.metrics_snapshot or {}).get("evidence_snapshot_hash") != facts_hash
                or (scoring_run.metrics_snapshot or {}).get("profile_hash")
                != (scoring_run.profile_hash or None)
            ):
                raise AgentHubError(
                    "AGENT_RELEASE_SCORING_EVIDENCE_MISMATCH",
                    "The scoring revision and assessment must bind the same evidence snapshot.",
                    409,
                )
        baseline_variant, candidate_variant = await experiments.verify_release_variants(
            session,
            context=context,
            run=run,
            variant_ids=(comparison.baseline_variant_id, comparison.candidate_variant_id),
        )
        baseline_spec = self._verified_spec(baseline)
        candidate_spec = self._verified_spec(candidate)
        self._verify_variant(baseline, baseline_spec, baseline_variant)
        self._verify_variant(candidate, candidate_spec, candidate_variant)
        await self._check_dependencies(session, context, candidate, candidate_spec)
        return await self._transition(
            session,
            agent,
            operation_id=operation_id,
            request_hash=request_hash,
            actor_id=actor_id,
            expected_version_id=baseline.id,
            target_version_id=candidate.id,
            decision_id=decision.id,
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
        await self._check_dependencies(session, context, target, self._verified_spec(target))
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
        if version.resolved_spec_hash != canonical_json_hash(
            version.resolved_spec
        ) or version.spec_schema_version != version.resolved_spec.get("spec_schema_version"):
            raise AgentHubError(
                "AGENT_VERSION_INTEGRITY_ERROR", "The published agent version is invalid.", 409
            )
        return parse_frozen_agent_spec(version.resolved_spec, workspace_id=version.workspace_id)

    @staticmethod
    def _verify_variant(
        version: AgentVersion, spec: FrozenAgentSpec, variant: EvaluationExperimentVariant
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
        if normalize_knowledge_snapshots(expected) != normalize_knowledge_snapshots(
            variant.effective_knowledge_snapshots
        ):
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
        for profile in spec.model_plan.chain:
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
        for definition in tools:
            enabled_tool = await session.scalar(
                select(Tool.id)
                .join(
                    ToolRevision,
                    (ToolRevision.workspace_id == Tool.workspace_id)
                    & (ToolRevision.tool_id == Tool.id),
                )
                .where(
                    Tool.workspace_id == version.workspace_id,
                    ToolRevision.id == definition.revision_id,
                    Tool.enabled.is_(True),
                )
                .with_for_update(read=True, of=Tool)
            )
            if enabled_tool is None:
                raise _dependency_error()
            if definition.mcp_connection_id is not None:
                connection = await session.scalar(
                    select(McpConnection.id)
                    .where(
                        McpConnection.workspace_id == version.workspace_id,
                        McpConnection.id == definition.mcp_connection_id,
                        McpConnection.enabled.is_(True),
                        (McpConnection.auth_type != McpAuthType.BEARER)
                        | McpConnection.secret_ciphertext.is_not(None),
                    )
                    .with_for_update(read=True)
                )
                if connection is None:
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
