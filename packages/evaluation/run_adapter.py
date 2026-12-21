"""Evaluation policy, pilot budget and evidence for the Run application service."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.policy.binding import (
    evidence_scope,
    linked_experiment,
    load_binding,
    restore_run_origin,
    validate_binding_identity,
)
from packages.evaluation.support_pilot_dev import (
    bind_ordinary_support_run,
    ordinary_support_attempt,
)


class RunGovernance:
    restore_origin = staticmethod(restore_run_origin)
    bind_pilot = staticmethod(bind_ordinary_support_run)
    pilot_attempt = staticmethod(ordinary_support_attempt)

    async def model_dispatch_scope(
        self, session: AsyncSession, *, workspace_id: UUID, run_id: UUID, actor_id: UUID
    ) -> str:
        binding = await load_binding(session, workspace_id=workspace_id, agent_run_id=run_id)
        link = await linked_experiment(session, workspace_id=workspace_id, agent_run_id=run_id)
        if binding is not None:
            await validate_binding_identity(session, binding, link, actor_id=actor_id)
        return evidence_scope(
            binding, link, workspace_id=workspace_id, run_id=run_id, actor_id=actor_id
        )

    async def record_model_attempt(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        run_id: UUID,
        actor_id: UUID,
        dispatch_scope: str | None,
        sequence_number: int,
        kind: str,
        status: str,
        actor_role: str,
        inference_origin: str,
    ) -> None:
        binding = await load_binding(
            session, workspace_id=workspace_id, agent_run_id=run_id, lock=True
        )
        link = await linked_experiment(session, workspace_id=workspace_id, agent_run_id=run_id)
        if binding is not None or dispatch_scope is not None:
            current = evidence_scope(
                binding, link, workspace_id=workspace_id, run_id=run_id, actor_id=actor_id
            )
            if current != dispatch_scope:
                raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Model identity changed.", 409)
        if binding is None:
            # Only a persisted legacy link permits a step with no formal evidence.
            if link is not None and link.policy_version_id is None:
                return
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        await validate_binding_identity(session, binding, link, actor_id=actor_id)
        case_id = link.case_id if link is not None else binding.case_result_id
        await EvidenceService(session).record_fact(
            workspace_id=workspace_id,
            experiment_run_id=binding.experiment_run_id,
            kind="MODEL_ATTEMPT",
            payload_safe_json={
                "actor_role": actor_role,
                "inference_origin": inference_origin,
                "status": status,
                "trial_key": str(case_id or run_id),
            },
            dedup_key=f"MODEL_ATTEMPT:{run_id}:{sequence_number}:{kind}",
            source_service="agent_runtime",
            case_result_id=case_id,
            agent_run_id=run_id,
            trust_domain="MODEL_GATEWAY",
        )
