"""Resolve persisted approval provenance and append evidence in the supplied session."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.policy.binding import linked_experiment, restore_run_origin
from packages.evaluation.policy.models import EvaluationRunBinding


@dataclass(frozen=True)
class _Scope:
    session: AsyncSession
    workspace_id: UUID
    run_id: UUID
    origin: Literal["API", "LEGACY", "FROZEN"]
    binding: EvaluationRunBinding | None

    async def record_decision(
        self, *, approval_id: UUID, logical_action_id: str, tool_identity: str, decision: str
    ) -> None:
        binding = self.binding
        if binding is not None:
            await EvidenceService(self.session).record_fact(
                workspace_id=self.workspace_id,
                experiment_run_id=binding.experiment_run_id,
                kind="APPROVAL_FACT",
                payload_safe_json={
                    "actor_role": "HUMAN",
                    "execution_origin": "EVALUATION_SANDBOX",
                    "decision": decision,
                    "logical_action_id": logical_action_id,
                    "tool_identity": tool_identity,
                    "trial_key": str(binding.case_result_id or self.run_id),
                },
                dedup_key=f"APPROVAL_FACT:{approval_id}",
                source_service="approval_service",
                case_result_id=binding.case_result_id,
                agent_run_id=self.run_id,
                trust_domain="APPROVAL",
            )


class ApprovalEvidence:
    async def resolve(
        self, session: AsyncSession, *, workspace_id: UUID, run_id: UUID, actor_id: UUID
    ) -> _Scope:
        # Run IDs are globally unique. A foreign binding must never look like an API Run.
        foreign = await session.scalar(
            select(EvaluationRunBinding.id)
            .where(
                EvaluationRunBinding.agent_run_id == run_id,
                EvaluationRunBinding.workspace_id != workspace_id,
            )
            .limit(1)
        )
        if foreign is not None:
            raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Evaluation workspace mismatch.", 409)
        # Keep the row used for evidence stable while the shared policy validator
        # checks the actor, case link, published version and hash.
        binding = await session.scalar(
            select(EvaluationRunBinding)
            .where(
                EvaluationRunBinding.workspace_id == workspace_id,
                EvaluationRunBinding.agent_run_id == run_id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        origin = await restore_run_origin(
            session, workspace_id=workspace_id, agent_run_id=run_id, actor_id=actor_id
        )
        if origin == "API":
            return _Scope(session, workspace_id, run_id, "API", None)
        if binding is not None:
            return _Scope(session, workspace_id, run_id, "FROZEN", binding)
        # A missing row cannot be locked. A concurrent first binding may have
        # appeared during origin restoration. Never drop its approval evidence.
        link = await linked_experiment(session, workspace_id=workspace_id, agent_run_id=run_id)
        if link is None or link.policy_version_id is not None:
            raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Evaluation binding changed.", 409)
        return _Scope(session, workspace_id, run_id, "LEGACY", None)
