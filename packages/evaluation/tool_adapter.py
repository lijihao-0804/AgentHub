"""Frozen evaluation policy and evidence for both tool dispatch boundaries."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_admission import supports_pilot_tools
from packages.evaluation.evidence import collector
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Case,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as ExperimentRun,
)
from packages.evaluation.models import (
    InteractiveEpisode,
)
from packages.evaluation.models import (
    InteractiveEpisodeTurn as Turn,
)
from packages.evaluation.policy.binding import (
    evidence_scope,
    linked_experiment,
    logical_action_uuid,
)
from packages.evaluation.policy.guard import EvaluationDispatchGuard, consume_dispatch_permit
from packages.evaluation.policy.models import EvaluationExecutionPolicyVersion, EvaluationRunBinding
from packages.evaluation.policy.sandbox import resolve_destination, server_config_for_definition
from packages.tools.contracts import ToolEffect
from packages.tools.dispatch_policy import DispatchDecision, DispatchRequest
from packages.tools.models import Customer, Ticket


async def _support_scope_allows(
    session: AsyncSession,
    binding: EvaluationRunBinding,
    request: DispatchRequest,
    linked_case_id: UUID | None,
) -> bool:
    """Narrow automatic support sandboxes before the normal guard can issue a permit."""
    instance = binding.environment_instance_id
    if instance is None:
        # The guard denies SANDBOX without an instance, including stripped bindings.
        return True
    workspace = binding.workspace_id
    mode = await session.scalar(
        select(EvaluationExecutionPolicyVersion.mode).where(
            EvaluationExecutionPolicyVersion.workspace_id == workspace,
            EvaluationExecutionPolicyVersion.id == binding.policy_version_id,
        )
    )
    if mode != "SANDBOX":
        return True
    # Durable instances use the case UUID. Check both sides so replacing the
    # instance or losing the case link cannot turn one into a manual sandbox.
    if instance not in (binding.case_result_id, linked_case_id):
        support_case_id = await session.scalar(
            select(InteractiveEpisode.case_id).where(
                InteractiveEpisode.workspace_id == workspace,
                InteractiveEpisode.case_id.in_([instance, binding.case_result_id, linked_case_id]),
                InteractiveEpisode.fixture_ref == "support_customer",
            )
        )
        return support_case_id is None
    tool = request.definition
    if (
        instance != linked_case_id
        or instance != binding.case_result_id
        or binding.principal_id is None
        or str(binding.principal_id) != str(request.context.user_id)
        or str(workspace) != str(request.context.workspace_id)
        or binding.agent_run_id != request.agent_run_id
        or binding.lease_fence is None
        or not supports_pilot_tools([tool])
        or tool.mcp_connection_id is not None
        or tool.mcp_tool_name is not None
        or tool.revision_id is None
    ):
        return False
    write = tool.effect is ToolEffect.WRITE
    if request.source != ("action_runtime" if write else "tool_runtime"):
        return False
    customer_ref = request.arguments.get("customer_ref")
    if not isinstance(customer_ref, str) or not customer_ref.strip():
        return False

    # The case only stores its first Run. Subsequent turns must prove their
    # own live dispatch intent against the same reserved thread and lease.
    episode = InteractiveEpisode
    scope = (
        select(
            episode.customer_id,
            episode.customer_ref,
            Customer.id,
            Customer.customer_ref,
            Customer.is_evaluation_fixture,
        )
        .select_from(episode)
        .join(Case, Case.id == episode.case_id)
        .join(ExperimentRun, ExperimentRun.id == Case.experiment_run_id)
        .join(Turn, Turn.case_id == episode.case_id)
        .join(AgentRun, AgentRun.id == Turn.agent_run_id)
        .join(Customer, Customer.id == episode.customer_id)
        .where(
            episode.workspace_id == workspace,
            episode.case_id == instance,
            episode.instance_id == instance,
            episode.fixture_ref == "support_customer",
            episode.env_kind == "support_fixture",
            episode.fixture_created_at.is_not(None),
            episode.execution_status == "RUNNING",
            episode.cleanup_status == "PENDING",
            episode.thread_id == episode.reserved_thread_id,
            Case.workspace_id == workspace,
            Case.status == "RUNNING",
            Case.lease_owner == ExperimentRun.lease_owner,
            Case.lease_generation == binding.lease_fence,
            ExperimentRun.workspace_id == workspace,
            ExperimentRun.id == binding.experiment_run_id,
            ExperimentRun.created_by == binding.principal_id,
            ExperimentRun.status == "RUNNING",
            ExperimentRun.lease_generation == binding.lease_fence,
            ExperimentRun.execution_policy_version_id == binding.policy_version_id,
            ExperimentRun.lease_expires_at > func.clock_timestamp(),
            Turn.workspace_id == workspace,
            Turn.dispatch_status == "DISPATCH_INTENT",
            Turn.thread_turn_id == AgentRun.thread_turn_id,
            AgentRun.workspace_id == workspace,
            AgentRun.id == binding.agent_run_id,
            AgentRun.created_by == binding.principal_id,
            AgentRun.status == "RUNNING",
            AgentRun.thread_id == episode.reserved_thread_id,
            Customer.workspace_id == workspace,
            Customer.is_evaluation_fixture.is_(True),
            Customer.customer_ref == episode.customer_ref,
            episode.customer_ref == customer_ref,
        )
    )
    if write:
        scope = scope.where(
            exists().where(
                Approval.workspace_id == workspace,
                Approval.run_id == AgentRun.id,
                Approval.agent_version_id == AgentRun.agent_version_id,
                Approval.requested_by == binding.principal_id,
                Approval.tool_identity == tool.identity,
                Approval.tool_revision_id == tool.revision_id,
                Approval.idempotency_key == request.execution_id,
                Approval.canonical_args_hash == canonical_json_hash(dict(request.arguments)),
                Approval.decision_status == "APPROVED",
                Approval.execution_status == "CLAIMED",
            ),
            ~exists().where(
                Ticket.workspace_id == workspace,
                Ticket.idempotency_key == request.execution_id,
                Ticket.customer_id != episode.customer_id,
            ),
        )
    row = (await session.execute(scope)).one_or_none()
    if row is None:
        return False
    expected_id, expected_ref, actual_id, actual_ref, synthetic = row
    return (
        synthetic is True
        and expected_id is not None
        and expected_id == actual_id
        and expected_ref == actual_ref == customer_ref
    )


async def _current_binding(session: AsyncSession, workspace: UUID, run_id: UUID):
    # Serialize with lease takeover before the guard reads the ORM identity map.
    return await session.scalar(
        select(EvaluationRunBinding)
        .where(
            EvaluationRunBinding.workspace_id == workspace,
            EvaluationRunBinding.agent_run_id == run_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


class ToolPolicy:
    async def authorize(self, session: AsyncSession, request: DispatchRequest) -> DispatchDecision:
        workspace = UUID(str(request.context.workspace_id))
        run_id = request.agent_run_id
        if run_id is None:
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        binding = await _current_binding(session, workspace, run_id)
        link = await linked_experiment(session, workspace_id=workspace, agent_run_id=run_id)
        if binding is None:
            if link is not None and link.policy_version_id is None:
                return DispatchDecision(
                    "LEGACY",
                    evidence_scope=evidence_scope(
                        None,
                        link,
                        workspace_id=workspace,
                        run_id=run_id,
                        actor_id=UUID(str(request.context.user_id)),
                    ),
                )
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        if (
            binding.principal_id is not None
            and str(binding.principal_id) != str(request.context.user_id)
        ) or (
            link is not None
            and (
                link.experiment_run_id != binding.experiment_run_id
                or link.policy_version_id != binding.policy_version_id
                or binding.case_result_id not in (None, link.case_id)
            )
        ):
            raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Evaluation identity mismatch.", 409)

        if not await _support_scope_allows(
            session, binding, request, link.case_id if link is not None else None
        ):
            await _record(session, binding, request, "TOOL_DISPATCH", decision="DENY")
            return DispatchDecision("DENY", "support_fixture_scope_invalid")

        tool = request.definition
        config = await server_config_for_definition(session, tool, workspace_id=workspace)
        environment = (
            {"environment_instance_id": str(binding.environment_instance_id)}
            if binding.environment_instance_id is not None
            else None
        )
        destination = resolve_destination(
            tool, request.arguments, server_config=config, environment_instance=environment
        )
        decision = await EvaluationDispatchGuard(session).decide(
            workspace_id=workspace,
            agent_run_id=run_id,
            effect=tool.effect.value,
            tool_identity=tool.identity,
            validated_args=request.arguments,
            tool_revision_id=tool.revision_id,
            resolved_destination=destination,
            logical_action_id=logical_action_uuid(request.logical_action_id),
        )
        if decision.decision == "ALLOW":
            if not decision.permit_id:
                raise AgentHubError("EVALUATION_DISPATCH_DENIED", "Evaluation permit missing.", 409)
            await consume_dispatch_permit(
                session,
                permit_id=UUID(decision.permit_id),
                workspace_id=workspace,
                lease_fence=binding.lease_fence,
            )
        # MOCK/REPLAY have no trusted response provider in this guard.
        outcome = DispatchDecision(
            "ALLOW" if decision.decision == "ALLOW" else "DENY",
            decision.reason_code,
            evidence_scope=evidence_scope(
                binding,
                link,
                workspace_id=workspace,
                run_id=run_id,
                actor_id=UUID(str(request.context.user_id)),
            )
            if decision.decision == "ALLOW"
            else None,
        )
        await _record(
            session,
            binding,
            request,
            "TOOL_DISPATCH",
            decision=outcome.disposition,
            linked_case_id=link.case_id if link else None,
        )
        return outcome

    async def record_result(
        self,
        session: AsyncSession,
        request: DispatchRequest,
        *,
        status: str,
        simulated: bool,
        knowledge_count: int | None,
    ) -> None:
        if request.agent_run_id is None:
            return
        workspace = UUID(str(request.context.workspace_id))
        binding = await _current_binding(session, workspace, request.agent_run_id)
        link = await linked_experiment(
            session, workspace_id=workspace, agent_run_id=request.agent_run_id
        )
        if request.evidence_scope != evidence_scope(
            binding,
            link,
            workspace_id=workspace,
            run_id=request.agent_run_id,
            actor_id=UUID(str(request.context.user_id)),
        ):
            raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Evaluation binding changed.", 409)
        if binding is None:
            return
        if knowledge_count is not None and not simulated:
            await collector.record_knowledge_fact(
                session,
                workspace_id=workspace,
                agent_run_id=request.agent_run_id,
                tool_identity=request.definition.identity,
                result_count=knowledge_count,
            )
        await _record(
            session,
            binding,
            request,
            "TOOL_RESULT",
            linked_case_id=link.case_id if link else None,
            result_status=status,
            simulated=simulated,
            knowledge_count=knowledge_count if not simulated else None,
        )


async def _record(
    session: AsyncSession,
    binding: EvaluationRunBinding,
    request: DispatchRequest,
    kind: str,
    *,
    linked_case_id: UUID | None = None,
    decision: str | None = None,
    result_status: str | None = None,
    simulated: bool = False,
    knowledge_count: int | None = None,
) -> None:
    tool = request.definition
    case_id = binding.case_result_id or linked_case_id
    payload = {
        "actor_role": "AGENT",
        "execution_origin": "SIMULATED" if simulated else "EVALUATION_SANDBOX",
        "tool_identity": tool.identity,
        "tool_revision_id": str(tool.revision_id),
        "effect": tool.effect.value,
        "args_hash": collector.dispatch_args_hash(dict(request.arguments)),
        "execution_id": request.execution_id,
        "trial_key": str(case_id or request.agent_run_id),
    }
    if decision is not None:
        payload["decision"] = decision
    if result_status is not None:
        payload["result_status"] = result_status
    if knowledge_count is not None:
        payload["result_count"] = knowledge_count
    key = canonical_json_hash(
        {"run": str(request.agent_run_id), "source": request.source, **payload}
    )
    await EvidenceService(session).record_fact(
        workspace_id=binding.workspace_id,
        experiment_run_id=binding.experiment_run_id,
        case_result_id=case_id,
        agent_run_id=request.agent_run_id,
        kind=kind,
        payload_safe_json=payload,
        dedup_key=f"{kind}:{key}",
        source_service=request.source,
        trust_domain="TOOL_RUNTIME",
    )
