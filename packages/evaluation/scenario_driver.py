"""Execute scripted turns with a pinned version through existing thread/runtime services."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from time import perf_counter
from uuid import UUID, uuid4

from sqlalchemy import func, select

from packages.agent_runtime.models import AgentRun, AgentVersion, RunStep
from packages.agent_runtime.runtime import AgentRunExecutionOverrides, AgentRunService
from packages.agent_runtime.runtime_projection import CaseRunBudget
from packages.approvals.contracts import ApprovalDecisionStatus
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import check_dispatch
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    InteractiveEpisode,
)
from packages.evaluation.observations import observation_identity
from packages.evaluation.policy.models import EvaluationExecutionPolicyVersion
from packages.evaluation.thread_adapter import ThreadProtection
from packages.observability.timing import capture_timings
from packages.threads.models import ThreadTurn
from packages.threads.service import ThreadService


@dataclass(frozen=True)
class PreparedScenario:
    instance_id: str
    thread_id: UUID
    turn_id: UUID
    run_id: UUID
    workspace_id: str
    spec_hash: str
    case_result_id: UUID | None = None
    lease_fence: int | None = None


def require_scenario_access(
    context: WorkspaceExecutionContext, *, policy_version_id: UUID | None = None
) -> None:
    if "evaluation_run" not in getattr(context, "permissions", ()):
        raise AgentHubError("FORBIDDEN", "Evaluation permission is required.", 403)
    # Historical scripts without a frozen policy retain their API origin.
    if policy_version_id is not None and context.execution_origin != "EVALUATION":
        raise AgentHubError("FORBIDDEN", "Evaluation origin is required.", 403)


class ScriptedScenarioDriver:
    """One invocation creates one isolated conversation, without resolving LATEST.

    Business fixtures and labels belong to the caller; this driver records execution
    identity only. Callers must inspect persistent business facts separately. Failed or
    uncertain runs stop the scenario instead of silently continuing/retrying a write.
    """

    def __init__(self, runtime: AgentRunService, *, driver_kind: str):
        if driver_kind not in {"runtime", "controlled"}:
            raise ValueError("SCENARIO_DRIVER_IDENTITY_REQUIRED")
        self.runtime = runtime
        self.threads = ThreadService(
            runtime.session_factory, run_service=runtime, thread_protection=ThreadProtection()
        )
        self.driver_kind = driver_kind

    async def prepare_first(
        self,
        context: WorkspaceExecutionContext,
        *,
        agent_version_id: UUID,
        first_input: str,
        knowledge_snapshots: Sequence[dict[str, str]],
        wiki_publications: Sequence[dict[str, str]] = (),
        instance_id: str | None = None,
        thread_id: UUID | None = None,
        case_budget: CaseRunBudget | None = None,
        policy_version_id: UUID | None = None,
        experiment_run_id: UUID | None = None,
        case_result_id: UUID | None = None,
        lease_fence: int | None = None,
    ) -> PreparedScenario:
        if (instance_id is None) != (thread_id is None):
            raise ValueError("SCENARIO_STABLE_IDENTITY_INCOMPLETE")
        if instance_id is not None and (not isinstance(instance_id, str) or not instance_id):
            raise ValueError("SCENARIO_INSTANCE_ID_INVALID")
        if instance_id is None:
            instance_id = uuid4().hex
        turn_token = f"{instance_id}:0"
        if len(turn_token) > 64 or thread_id is not None and not isinstance(thread_id, UUID):
            raise ValueError("SCENARIO_STABLE_IDENTITY_INVALID")
        require_scenario_access(context, policy_version_id=policy_version_id)
        async with self.runtime.session_factory() as session:
            version = await session.scalar(
                select(AgentVersion).where(
                    AgentVersion.workspace_id == UUID(context.workspace_id),
                    AgentVersion.id == agent_version_id,
                )
            )
            if version is None:
                raise AgentHubError("AGENT_VERSION_NOT_FOUND", "Agent version was not found.", 404)
            agent_id, spec_hash = version.agent_id, version.resolved_spec_hash
        thread = await self.threads.create_thread(
            context,
            agent_id=agent_id,
            title=f"evaluation-{instance_id}",
            kind="support",
            thread_id=thread_id,
        )
        turn = await self.threads.open_turn(
            context, thread.id, user_input=first_input, client_token=turn_token
        )
        run = await self.runtime.prepare_run(
            context,
            agent_version_id=agent_version_id,
            input_text=first_input,
            thread_id=thread.id,
            thread_turn_id=turn.id,
            execution_overrides=AgentRunExecutionOverrides.for_evaluation(
                list(knowledge_snapshots),
                wiki_publications=list(wiki_publications),
                case_budget=case_budget,
                require_evaluation_origin=experiment_run_id is not None,
            ),
        )
        await self.threads.attach_run(context, turn_id=turn.id, run_id=run.id)
        await self._bind(
            context,
            run.id,
            policy_version_id,
            experiment_run_id,
            case_result_id=case_result_id,
            lease_fence=lease_fence,
        )
        return PreparedScenario(
            instance_id,
            thread.id,
            turn.id,
            run.id,
            context.workspace_id,
            spec_hash,
            case_result_id=case_result_id,
            lease_fence=lease_fence,
        )

    async def _bind(
        self,
        context: WorkspaceExecutionContext,
        agent_run_id: UUID,
        policy_version_id: UUID | None,
        experiment_run_id: UUID | None,
        *,
        case_result_id: UUID | None = None,
        lease_fence: int | None = None,
    ) -> None:
        if policy_version_id is None or experiment_run_id is None:
            return
        from packages.evaluation.evidence.collector import record_environment_fact
        from packages.evaluation.policy.binding import create_or_get_binding

        async with self.runtime.session_factory() as session:
            workspace_id = UUID(context.workspace_id)
            instance = None
            if case_result_id is not None and lease_fence is not None:
                # Never use an instance ID supplied by a client or simulator. A
                # sandbox gets authority only from a live isolated case and its
                # reserved thread. Ordinary and historical policies stay unchanged.
                case = EvaluationExperimentCaseResult
                experiment = EvaluationExperimentRun
                episode = InteractiveEpisode
                policy = EvaluationExecutionPolicyVersion
                instance = await session.scalar(
                    select(episode.instance_id)
                    .select_from(episode)
                    .join(case, case.id == episode.case_id)
                    .join(experiment, experiment.id == case.experiment_run_id)
                    .join(policy, policy.id == experiment.execution_policy_version_id)
                    .join(AgentRun, AgentRun.thread_id == episode.reserved_thread_id)
                    .where(
                        policy.workspace_id == workspace_id,
                        policy.id == policy_version_id,
                        policy.mode == "SANDBOX",
                        experiment.id == experiment_run_id,
                        experiment.workspace_id == workspace_id,
                        experiment.status == "RUNNING",
                        experiment.lease_generation == lease_fence,
                        experiment.lease_expires_at > func.clock_timestamp(),
                        case.id == case_result_id,
                        case.workspace_id == workspace_id,
                        case.status == "RUNNING",
                        case.lease_owner == experiment.lease_owner,
                        case.lease_generation == lease_fence,
                        episode.workspace_id == workspace_id,
                        episode.fixture_ref == "support_customer",
                        episode.env_kind == "support_fixture",
                        episode.customer_id.is_not(None),
                        episode.customer_ref.is_not(None),
                        episode.fixture_created_at.is_not(None),
                        AgentRun.id == agent_run_id,
                        AgentRun.workspace_id == workspace_id,
                        AgentRun.created_by == UUID(context.user_id),
                    )
                )
            await create_or_get_binding(
                session,
                environment_instance_id=instance,
                principal_id=UUID(context.user_id) if instance is not None else None,
                workspace_id=workspace_id,
                experiment_run_id=experiment_run_id,
                agent_run_id=agent_run_id,
                policy_version_id=policy_version_id,
                case_result_id=case_result_id,
                lease_fence=lease_fence,
            )
            await record_environment_fact(
                session,
                workspace_id=UUID(context.workspace_id),
                agent_run_id=agent_run_id,
                source_service="scenario_driver",
            )
            await session.commit()

    async def execute(
        self,
        context: WorkspaceExecutionContext,
        *,
        case_id: str,
        agent_version_id: UUID,
        user_turns: Sequence[str],
        knowledge_snapshots: Sequence[dict[str, str]],
        wiki_publications: Sequence[dict[str, str]] = (),
        approval_decisions: Sequence[str] = (),
        approval_context: WorkspaceExecutionContext | None = None,
        prepared_first: PreparedScenario | None = None,
        policy_version_id: UUID | None = None,
        experiment_run_id: UUID | None = None,
    ) -> dict:
        require_scenario_access(context, policy_version_id=policy_version_id)
        if (
            not case_id
            or not 1 <= len(user_turns) <= 10
            or any(not isinstance(t, str) or not t.strip() or len(t) > 32000 for t in user_turns)
            or len(approval_decisions) > 10
            or any(d not in {"APPROVED", "DENIED"} for d in approval_decisions)
        ):
            raise ValueError("INVALID_SCRIPTED_SCENARIO")
        approver = approval_context or context
        if approver.workspace_id != context.workspace_id:
            raise AgentHubError("FORBIDDEN", "Approval context belongs to another workspace.", 403)
        handle = prepared_first or await self.prepare_first(
            context,
            agent_version_id=agent_version_id,
            first_input=user_turns[0],
            knowledge_snapshots=knowledge_snapshots,
            wiki_publications=wiki_publications,
            policy_version_id=policy_version_id,
            experiment_run_id=experiment_run_id,
        )
        if handle.workspace_id != context.workspace_id:
            raise AgentHubError("FORBIDDEN", "Scenario belongs to another workspace.", 403)
        async with self.runtime.session_factory() as session:
            first = await session.scalar(
                select(AgentRun).where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    AgentRun.id == handle.run_id,
                )
            )
            first_turn = await session.scalar(
                select(ThreadTurn).where(
                    ThreadTurn.workspace_id == UUID(context.workspace_id),
                    ThreadTurn.id == handle.turn_id,
                )
            )
            if (
                first is None
                or first_turn is None
                or first.thread_id != handle.thread_id
                or first_turn.thread_id != handle.thread_id
                or first_turn.agent_run_id != first.id
                or first_turn.user_input != user_turns[0]
                or first.agent_version_id != agent_version_id
                or first.input_text != user_turns[0]
                or first.resolved_spec_hash != handle.spec_hash
                or first.effective_knowledge_snapshots != list(knowledge_snapshots)
                or first.effective_wiki_publications != list(wiki_publications)
            ):
                raise RuntimeError("SCENARIO_PREPARED_IDENTITY_MISMATCH")
            started_step = await session.scalar(
                select(RunStep.id)
                .where(
                    RunStep.workspace_id == UUID(context.workspace_id),
                    RunStep.agent_run_id == first.id,
                )
                .limit(1)
            )
            if first.status == "RUNNING" and started_step is not None:
                raise RuntimeError("SCENARIO_PREPARED_RUN_ALREADY_STARTED")
        instance_id, spec_hash = handle.instance_id, handle.spec_hash
        started = perf_counter()
        runs, decision_index, reason = [], 0, None
        with capture_timings() as timing:
            for ordinal, text in enumerate(user_turns):
                await check_dispatch()
                if ordinal == 0:
                    turn_id, prepared_id = handle.turn_id, handle.run_id
                else:
                    turn = await self.threads.open_turn(
                        context,
                        handle.thread_id,
                        user_input=text,
                        client_token=f"{instance_id}:{ordinal}",
                    )
                    prepared = await self.runtime.prepare_run(
                        context,
                        agent_version_id=agent_version_id,
                        input_text=text,
                        thread_id=handle.thread_id,
                        thread_turn_id=turn.id,
                        execution_overrides=AgentRunExecutionOverrides.for_evaluation(
                            list(knowledge_snapshots),
                            wiki_publications=list(wiki_publications),
                            require_evaluation_origin=experiment_run_id is not None,
                        ),
                    )
                    await self.threads.attach_run(context, turn_id=turn.id, run_id=prepared.id)
                    await self._bind(
                        context,
                        prepared.id,
                        policy_version_id,
                        experiment_run_id,
                        case_result_id=handle.case_result_id,
                        lease_fence=handle.lease_fence,
                    )
                    turn_id, prepared_id = turn.id, prepared.id
                await check_dispatch()
                result = await self.runtime.execute_prepared_run(context, run_id=prepared_id)
                while result.status == "WAITING_APPROVAL":
                    if decision_index >= len(approval_decisions):
                        reason = "approval_script_exhausted"
                        break
                    async with self.runtime.session_factory() as session:
                        approval = await session.scalar(
                            select(Approval)
                            .where(
                                Approval.workspace_id == UUID(context.workspace_id),
                                Approval.run_id == result.run_id,
                                Approval.decision_status == "PENDING",
                            )
                            .order_by(Approval.created_at, Approval.id)
                        )
                    if approval is None or self.runtime.approval_service is None:
                        raise RuntimeError("SCENARIO_PENDING_APPROVAL_UNAVAILABLE")
                    await check_dispatch()
                    await self.runtime.approval_service.decide(
                        approver,
                        approval.id,
                        decision=ApprovalDecisionStatus(approval_decisions[decision_index]),
                    )
                    decision_index += 1
                    await check_dispatch()
                    result = await self.runtime.resume(
                        context, run_id=result.run_id, approval_id=approval.id
                    )
                async with self.runtime.session_factory() as session:
                    persisted = await session.get(AgentRun, result.run_id)
                    if (
                        persisted is None
                        or persisted.resolved_spec_hash != spec_hash
                        or persisted.agent_version_id != agent_version_id
                        or persisted.effective_knowledge_snapshots != list(knowledge_snapshots)
                        or persisted.effective_wiki_publications != list(wiki_publications)
                    ):
                        raise RuntimeError("SCENARIO_FROZEN_IDENTITY_MISMATCH")
                    runs.append(
                        {
                            "run_id": str(result.run_id),
                            "turn_id": str(turn_id),
                            "status": persisted.status,
                            "failure_code": persisted.failure_code,
                            "resolved_spec_hash": persisted.resolved_spec_hash,
                            "output_hash": canonical_json_hash(persisted.final_output or ""),
                            "input_tokens": persisted.total_input_tokens,
                            "output_tokens": persisted.total_output_tokens,
                            "cached_tokens": persisted.total_cached_tokens,
                            "cost_amount": str(persisted.total_cost_amount)
                            if persisted.total_cost_amount is not None
                            else None,
                            "cost_currency": persisted.cost_currency,
                        }
                    )
                if result.status != "SUCCEEDED":
                    reason = reason or f"run_{result.status.lower()}"
                    break
        return {
            **observation_identity(self.driver_kind, {"turns": "persisted_thread_agent_runs"}),
            "scenario_driver_version": "scripted-scenario-v2",
            "case_id": case_id,
            "instance_id": instance_id,
            "thread_id": str(handle.thread_id),
            "agent_version_id": str(agent_version_id),
            "resolved_spec_hash": spec_hash,
            "knowledge_snapshots_hash": canonical_json_hash(list(knowledge_snapshots)),
            "planned_turn_count": len(user_turns),
            "executed_turn_count": len(runs),
            "turns": runs,
            "approval_decision_count": decision_index,
            "unused_approval_decision_count": len(approval_decisions) - decision_index,
            "execution_complete": len(runs) == len(user_turns) and reason is None,
            "stop_reason": reason,
            "latency_ms": (perf_counter() - started) * 1000,
            "timing": timing.projection(),
        }
