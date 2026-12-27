"""AgentRunService: orchestration, persistence, streaming and frozen resolution."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import aclosing, nullcontext
from datetime import UTC, datetime
from types import EllipsisType
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer, with_expression

from packages.agent_runtime.adapters.langgraph import (
    LangGraphCheckpointAdapter,
    interrupt_payloads,
    resume_command,
)
from packages.agent_runtime.completed_action_recovery import (
    ResumeCheckpoint,
    verify_completed_action,
)
from packages.agent_runtime.context.default_history import seal_sources
from packages.agent_runtime.deepseek_v41_counter import (
    DeepseekV41TextCounter,
    load_configured_deepseek_v41_counter,
)
from packages.agent_runtime.event_store import (
    RunEventReader,
    RunEventRecorder,
    append_approval_wait_event,
    append_run_terminal_event,
    should_persist,
)
from packages.agent_runtime.event_wakeup import (
    DEFAULT_WAKEUP_FALLBACK_SECONDS,
    RunEventWakeupBus,
    WakeupDisconnectedError,
)
from packages.agent_runtime.events import AgentEvent, AgentEventEmitter, AgentEventType
from packages.agent_runtime.evidence_registry import (
    RAG_EVIDENCE_TOOL_IDENTITIES,
    visible_evidence_registry,
)
from packages.agent_runtime.execution_lease import run_execution_lease
from packages.agent_runtime.frozen import FrozenAgentSpec, parse_frozen_agent_spec
from packages.agent_runtime.history_checkpoint import verify_history_checkpoint_binding
from packages.agent_runtime.history_transcript import MAX_ENCODED_BYTES, build_turn_transcript
from packages.agent_runtime.local_summary_experiment import LocalSummaryExperimentPermit
from packages.agent_runtime.models import AgentRun, AgentVersion, RunStep
from packages.agent_runtime.run_budget_ledger import RunBudgetAttempt
from packages.agent_runtime.run_governance import RunGovernancePort, require_governance
from packages.agent_runtime.run_transitions import (
    apply_approval_state,
    has_unknown_delegation,
    mark_terminal,
    owns_execution,
    request_cancel,
    resume_wait,
)
from packages.agent_runtime.runtime_domains import RuntimeDomainPolicies
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_projection import (
    DEFAULT_STREAM_GRACE_SECONDS,
    DEFAULT_THREAD_CONTEXT_MAX_TURNS,
    STREAM_FOLLOW_STOP_STATUSES,
    AgentRunExecutionOverrides,
    AgentRunResult,
    AgentRunState,
    CaseRunBudget,
    _aggregate_usage,
    _approval_interrupt_payload,
    _assert_wiki_publication_not_revoked,
    _close_event_queue,
    _is_uncertain_action_failure,
    _queue_event,
    _run_result,
    _safe_end_span,
    _safe_start_span,
)
from packages.agent_runtime.stream_hub import RunStreamHub, RunStreamRegistry
from packages.agent_runtime.streaming import subscriptions
from packages.agent_runtime.summary_pricing import SnapshotPricingReader
from packages.agent_runtime.work_layer import (
    RunArtifactRecorder,
    ThreadContextProvider,
)
from packages.approvals import ApprovalExecutionStatus, ApprovalService
from packages.approvals.completed_checkpoint import (
    completed_action_matches,
    frozen_sources_match,
    pending_approval_writes_valid,
)
from packages.approvals.models import Approval, ApprovalPreference, PersonalApprovalRun
from packages.approvals.service import cancel_pending_in_session
from packages.control_plane.models import User
from packages.control_plane.rbac import APPROVE_ACTION
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import get_settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext, WorkspaceExecutionContext
from packages.knowledge.blob_store import BlobStore, LocalBlobStore
from packages.knowledge.models import KnowledgeSnapshot
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.memory.contracts import (
    MemorySelector,
    MemoryWriteQueue,
)
from packages.memory.models import MemoryExtractionJob
from packages.model_gateway.contracts import (
    ModelGateway,
)
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.pilot_budget_models import SupportPilotBudget, SupportPilotRun
from packages.model_gateway.run_budget_adapter import ModelAttemptBudget
from packages.observability import NoopTraceSink
from packages.observability.contracts import TraceSink
from packages.support.reply_scope_runtime import ReplyScopeProvider
from packages.support.ticket_cancellation import CancelledIntentProvider
from packages.threads.coach_models import thread_scope
from packages.threads.models import AgentThread, ThreadTurn
from packages.threads.protection import ThreadProtectionPort
from packages.tools.actions import ActionRuntime
from packages.tools.contracts import ToolSourceKind
from packages.tools.dispatch_policy import ToolDispatchPolicy
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from packages.wiki.models import WikiCompilation

logger = logging.getLogger(__name__)


def with_run_research_profile(
    access: WorkspaceExecutionContext, run: AgentRun
) -> WorkspaceExecutionContext:
    """Apply only the persisted preference. A null profile is authoritative too."""
    profile = getattr(run, "research_profile", None)
    if getattr(access, "research_profile", None) == profile:
        return access
    return access.model_copy(update={"research_profile": profile})


class AgentRunService:
    """Owns short persistence transactions around an in-memory graph run."""

    # Enabled only by the separate subject-checked Coach composition root.
    coach_only = False

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        model_gateway_factory: Callable[[AsyncSession], ModelGateway] | None = None,
        model_attempt_budget_factory: Callable[[AgentRun, int], ModelAttemptBudget] | None = None,
        run_governance: RunGovernancePort | None = None,
        thread_protection: ThreadProtectionPort | None = None,
        snapshot_pricing: SnapshotPricingReader | None = None,
        tool_policy: ToolDispatchPolicy | None = None,
        tool_runtime: ToolRuntime | None = None,
        trace_sink: TraceSink | None = None,
        credential_cipher: ProviderCredentialCipher | None = None,
        approval_service: ApprovalService | None = None,
        action_runtime: ActionRuntime | None = None,
        checkpoint_adapter: LangGraphCheckpointAdapter | None = None,
        thread_context_provider: ThreadContextProvider | None = None,
        reply_scope_provider: ReplyScopeProvider | None = None,
        cancelled_intent_provider: CancelledIntentProvider | None = None,
        memory_selector: MemorySelector | None = None,
        memory_writer: MemoryWriteQueue | None = None,
        terminal_observer: Callable[[UUID, UUID], object] | None = None,
        artifact_recorder: RunArtifactRecorder | None = None,
        tool_artifact_store: BlobStore | None = None,
        domain_policies: RuntimeDomainPolicies | None = None,
        summary_request_counter: DeepseekV41TextCounter | None | EllipsisType = ...,
        local_summary_experiment: LocalSummaryExperimentPermit | None = None,
        thread_context_max_turns: int = DEFAULT_THREAD_CONTEXT_MAX_TURNS,
        stream_grace_seconds: float = DEFAULT_STREAM_GRACE_SECONDS,
        stream_registry: RunStreamRegistry | None = None,
        event_wakeup: RunEventWakeupBus | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.trace_sink = trace_sink or NoopTraceSink()
        self.model_gateway_factory = model_gateway_factory or (
            lambda session: SqlAlchemyModelGateway(
                session,
                credential_cipher=credential_cipher,
                trace_sink=self.trace_sink,
            )
        )
        # Explicit composition only; existing Agents keep their current policy.
        self.model_attempt_budget_factory = model_attempt_budget_factory
        self.run_governance = run_governance
        self.thread_protection = thread_protection
        self.snapshot_pricing = snapshot_pricing
        self.tool_runtime = tool_runtime or ToolRuntime(
            session_factory=session_factory, tool_policy=tool_policy
        )
        self.approval_service = approval_service
        self.action_runtime = action_runtime
        self.checkpoint_adapter = checkpoint_adapter
        self.thread_context_provider = thread_context_provider
        self.reply_scope_provider = reply_scope_provider
        self.reply_scope_case_id: UUID | None = None
        self.cancelled_intent_provider = cancelled_intent_provider
        # Both halves of long-term memory are optional collaborators. A
        # deployment that wires neither behaves exactly as it did before the
        # feature existed, which is also what every unit test relies on.
        self.memory_selector = memory_selector
        self.memory_writer = memory_writer
        self.terminal_observer = terminal_observer
        self.domain_policies = domain_policies or RuntimeDomainPolicies()
        self.artifact_recorder = artifact_recorder
        self._tool_artifact_store = tool_artifact_store
        # Only standalone callers that omitted the binding inherit the process
        # setting. An application can explicitly disable the local tokenizer.
        if summary_request_counter is ...:
            summary_request_counter = (
                None
                if local_summary_experiment is not None
                else load_configured_deepseek_v41_counter(
                    get_settings().summary_deepseek_v41_tokenizer_path
                )
            )
        if local_summary_experiment is not None:
            if not isinstance(local_summary_experiment, LocalSummaryExperimentPermit):
                raise TypeError("local_summary_experiment must be a local permit")
            if not local_summary_experiment.matches_session_factory(session_factory):
                raise ValueError("local summary experiment does not match the runtime database")
            if model_attempt_budget_factory is None:
                raise ValueError(
                    "local summary experiments require the shared Run and research budget adapters"
                )
            if summary_request_counter is not None and not summary_request_counter.verified_source:
                raise ValueError("local summary experiment counter is not verified")
        self.local_summary_experiment = local_summary_experiment
        self.summary_request_counter = (
            local_summary_experiment.counter if local_summary_experiment is not None else None
        ) or summary_request_counter
        self.thread_context_max_turns = thread_context_max_turns
        self.stream_grace_seconds = stream_grace_seconds
        # A run is owned by its hub, not by whoever is currently reading it, so
        # that a dropped connection is not the same thing as "stop the run".
        self.stream_registry = stream_registry or RunStreamRegistry()
        self.event_reader = RunEventReader(session_factory)
        self.event_wakeup = event_wakeup

    @property
    def tool_artifact_store(self) -> BlobStore:
        if self._tool_artifact_store is None:
            self._tool_artifact_store = LocalBlobStore(get_settings().blob_root)
        return self._tool_artifact_store

    async def _notify_event_wakeup(self, run_id: UUID, *, sequence: int | None = None) -> None:
        event_wakeup = getattr(self, "event_wakeup", None)
        if event_wakeup is None:
            return
        try:
            await event_wakeup.notify(run_id, sequence=sequence)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("agent_run_event_wakeup_failed", extra={"run_id": str(run_id)})

    async def run(
        self,
        context: WorkspaceExecutionContext,
        *,
        agent_version_id: UUID,
        input_text: str,
        thread_id: UUID | None = None,
        thread_turn_id: UUID | None = None,
    ) -> AgentRunResult:
        self._require_permission(context, "agent_run")
        run = await self.prepare_run(
            context,
            agent_version_id=agent_version_id,
            input_text=input_text,
            thread_id=thread_id,
            thread_turn_id=thread_turn_id,
        )
        return await self.execute_prepared_run(context, run_id=run.id)

    async def prepare_run(
        self,
        context: WorkspaceExecutionContext,
        *,
        agent_version_id: UUID,
        input_text: str,
        execution_overrides: AgentRunExecutionOverrides | None = None,
        thread_id: UUID | None = None,
        thread_turn_id: UUID | None = None,
        turn_session: AsyncSession | None = None,
    ) -> AgentRun:
        """Persist a durable AgentRun before any external model/tool work begins."""

        self._require_permission(context, "agent_run")
        return await self._create_run(
            context,
            agent_version_id,
            input_text,
            execution_overrides=execution_overrides,
            thread_id=thread_id,
            turn_session=turn_session,
            thread_turn_id=thread_turn_id,
        )

    async def execute_prepared_run(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        case_budget: CaseRunBudget | None = None,
    ) -> AgentRunResult:
        self._require_permission(context, "agent_run")
        async with run_execution_lease(
            self.session_factory,
            UUID(context.workspace_id),
            run_id,
            allowed_statuses={"RUNNING", "CANCEL_REQUESTED"},
            case_id=case_budget.case_id if case_budget is not None else None,
            evaluation_actor=(
                UUID(str(context.user_id))
                if getattr(context, "execution_origin", "API") == "EVALUATION"
                else None
            ),
        ) as owner:
            if owner is None:
                return _run_result(await self.get_run(context, run_id))
            executor = self._with_case_budget(case_budget, owner)
            return await executor._execute_prepared_run_owned(
                context, run_id=run_id, execution_owner_token=owner
            )

    def _with_case_budget(
        self, case_budget: CaseRunBudget | None, execution_owner: str
    ) -> AgentRunService:
        if case_budget is None:
            return self
        # Bind the current lease without changing the service shared by other cases.
        executor = copy.copy(self)
        executor.reply_scope_case_id = case_budget.case_id
        executor.model_attempt_budget_factory = lambda run, model_round: case_budget.attempt_budget(
            run, model_round, execution_owner
        )
        return executor

    async def _execute_prepared_run_owned(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        execution_owner_token: str | None = None,
    ) -> AgentRunResult:
        """Execute an already persisted run; terminal runs are never duplicated."""

        self._require_permission(context, "agent_run")
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun).where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    thread_scope(AgentRun.thread_id, coach_only=self.coach_only),
                    AgentRun.id == run_id,
                )
            )
        if run is None:
            raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
        if run.status == "CANCEL_REQUESTED":
            return await self._complete_run(
                context,
                run.id,
                execution_owner_token=execution_owner_token,
                status="CANCELLED",
                final_output=None,
                failure_code=None,
                model_step_count=run.model_step_count,
                tool_call_count=run.tool_call_count,
                usage_records=[],
            )
        if run.status != "RUNNING":
            return _run_result(run)
        if not await self._frozen_wiki_publications_intact(run):
            return await self._complete_run(
                context,
                run.id,
                execution_owner_token=execution_owner_token,
                status="NEEDS_ATTENTION",
                final_output=None,
                failure_code="WIKI_PUBLICATION_UNAVAILABLE",
                model_step_count=run.model_step_count,
                tool_call_count=run.tool_call_count,
                usage_records=[],
            )
        agent_version_id = run.agent_version_id
        started = time.perf_counter()
        span = await _safe_start_span(
            self.trace_sink,
            "agent.run",
            {
                "workspace_id": context.workspace_id,
                "agent_version_id": str(agent_version_id),
                "run_id": str(run.id),
            },
        )
        state = self._initial_state(run, agent_version_id)
        graph: _AgentRunGraph | None = None
        try:
            context = await self._initial_run_context(context, run)
            graph = _AgentRunGraph(
                self,
                context,
                run,
                execution_owner_token=execution_owner_token,
            )
            final_state = await self._invoke_graph(graph, state, run)
            state = final_state
            approval_payload = _approval_interrupt_payload(final_state)
            if approval_payload is not None:
                result = await self._waiting_result(
                    context,
                    run,
                    model_step_count=int(state.get("model_round_count", 0)),
                    tool_call_count=int(state.get("tool_call_count", 0)),
                    usage_records=state.get("usage_records", []),
                    approval_payload=approval_payload,
                    execution_owner_token=execution_owner_token,
                )
                await _safe_end_span(
                    span,
                    {
                        "workspace_id": context.workspace_id,
                        "agent_version_id": str(agent_version_id),
                        "run_id": str(run.id),
                        "status": result.status,
                        "approval_id": approval_payload.get("approval_id"),
                        "logical_action_id": approval_payload.get("logical_action_id"),
                        "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                    },
                    status="ok",
                    failure_code=None,
                )
                return result
            failure_code = final_state.get("failure_code")
            status = final_state.get("run_status") or ("FAILED" if failure_code else "SUCCEEDED")
            final_output = final_state.get("final_output") if not failure_code else None
        except AgentHubError as error:
            failure_code = error.code
            status = (
                "NEEDS_ATTENTION"
                if failure_code in {"RUN_ACTOR_ACCESS_REVOKED", "RUN_EXECUTION_LEASE_LOST"}
                else "FAILED"
            )
            if graph is not None:
                state = {
                    **state,
                    "model_round_count": graph.model_round_count,
                    "tool_call_count": graph.tool_call_count,
                    "usage_records": graph.usage_records,
                }
            final_output = None
        except ModelGatewayError as error:
            failure_code = error.code.value
            status = "FAILED"
            final_output = None
        except Exception:
            logger.warning("agent_run_failed", exc_info=True)
            failure_code = "AGENT_RUN_FAILED"
            status = "FAILED"
            final_output = None
        result = await self._complete_run(
            context,
            run.id,
            execution_owner_token=execution_owner_token,
            status=status,
            final_output=final_output,
            failure_code=failure_code,
            model_step_count=int(state.get("model_round_count", 0)),
            tool_call_count=int(state.get("tool_call_count", 0)),
            usage_records=state.get("usage_records", []),
            turn_transcript=state.get("turn_transcript"),
            turn_evidence_registry=state.get("turn_evidence_registry"),
            pending_finish=graph.pending_finish if graph is not None else None,
        )
        await _safe_end_span(
            span,
            {
                "workspace_id": context.workspace_id,
                "agent_version_id": str(agent_version_id),
                "run_id": str(run.id),
                "status": result.status,
                "model_step_count": result.model_step_count,
                "tool_call_count": result.tool_call_count,
                "failure_code": result.failure_code,
                "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            },
            status="error" if result.failure_code else "ok",
            failure_code=result.failure_code,
        )
        return result

    async def _invoke_graph(
        self, graph: _AgentRunGraph, state: AgentRunState | Any, run: AgentRun
    ) -> AgentRunState:
        if self.checkpoint_adapter is None:
            return await graph.invoke(state)
        async with self.checkpoint_adapter.checkpointer() as checkpointer:
            return await graph.invoke(
                state,
                checkpointer=checkpointer,
                config=self.checkpoint_adapter.config_for_run(run.workspace_id, run.id),
            )

    async def resume(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        approval_id: UUID,
        case_budget: CaseRunBudget | None = None,
    ) -> AgentRunResult:
        # Approval routes have already persisted the decision. Resuming it
        # executes under the original Run actor's current grants.
        if APPROVE_ACTION not in context.permissions:
            self._require_permission(context, "agent_run")
        async with run_execution_lease(
            self.session_factory,
            UUID(context.workspace_id),
            run_id,
            allowed_statuses={"WAITING_APPROVAL"},
            case_id=case_budget.case_id if case_budget is not None else None,
            evaluation_actor=(
                UUID(str(context.user_id))
                if getattr(context, "execution_origin", "API") == "EVALUATION"
                else None
            ),
        ) as owner:
            if owner is None:
                return _run_result(await self.get_run(context, run_id))
            executor = self._with_case_budget(case_budget, owner)
            return await executor._resume_owned(
                context,
                run_id=run_id,
                approval_id=approval_id,
                execution_owner_token=owner,
            )

    async def _resume_owned(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        approval_id: UUID,
        execution_owner_token: str | None = None,
    ) -> AgentRunResult:
        """Resume the same durable Run after a decision has been persisted."""

        run: AgentRun | None = None
        runtime_context: WorkspaceExecutionContext | None = None
        approval: Approval | None = None
        graph: _AgentRunGraph | None = None
        recorder: RunEventRecorder | None = None
        result: AgentRunResult | None = None
        raised = False
        normal_return = False

        async def fail_resume(actor, failed_run_id, code):
            return await self._fail_resume_safely(
                actor, failed_run_id, code, execution_owner_token=execution_owner_token
            )

        inactive_approval_request = False
        try:
            async with self.session_factory() as session:
                run = await session.scalar(
                    select(AgentRun)
                    .where(
                        AgentRun.workspace_id == UUID(context.workspace_id),
                        thread_scope(AgentRun.thread_id, coach_only=self.coach_only),
                        AgentRun.id == run_id,
                    )
                    .with_for_update()
                )
                if run is None:
                    raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
                if run.status != "WAITING_APPROVAL":
                    normal_return = True
                    return _run_result(run)
                if run.waiting_approval_id is not None and run.waiting_approval_id != approval_id:
                    inactive_approval_request = True
                    raise AgentHubError(
                        "APPROVAL_RESUME_MISMATCH",
                        "The approval is not the active durable interrupt.",
                        409,
                    )
            try:
                runtime_context = await self._authoritative_run_context(context, run)
            except AgentHubError as error:
                if not error.code.startswith("EVALUATION_"):
                    raise
                return await fail_resume(context, run.id, error.code)
            if self.approval_service is None or self.checkpoint_adapter is None:
                raise AgentHubError(
                    "CHECKPOINT_NOT_CONFIGURED",
                    "Durable approval resume is not configured.",
                    503,
                )
            approval = await self._load_resume_approval(runtime_context, run, approval_id)
            # The interrupt can point at a different approval than the one
            # whose dispatch lost its receipt. Never start a sibling first.
            async with self.session_factory() as session:
                uncertain = await session.scalar(
                    select(Approval.id)
                    .where(
                        Approval.workspace_id == run.workspace_id,
                        Approval.run_id == run.id,
                        Approval.execution_status.in_(("CLAIMED", "UNKNOWN_OUTCOME")),
                    )
                    .limit(1)
                )
            if uncertain is not None:
                return await fail_resume(runtime_context, run.id, "ACTION_RECONCILIATION_REQUIRED")
            # A first quorum vote, stale worker delivery or direct resume must
            # never consume a pending interrupt.
            if approval.decision_status == "PENDING":
                normal_return = True
                return _run_result(run)
            checkpoint_error, resume = await self._validate_resume_checkpoint(run, approval)
            if checkpoint_error is not None or resume is None:
                raise AgentHubError(
                    checkpoint_error or "APPROVAL_CHECKPOINT_INVALID",
                    "The durable approval checkpoint is invalid.",
                    409,
                )
            if not await self._frozen_wiki_publications_intact(run):
                raise AgentHubError(
                    "WIKI_PUBLICATION_UNAVAILABLE",
                    "The frozen Wiki publication is no longer available.",
                    409,
                )
            required_permissions = await self._resume_required_permissions(run, approval)
            if not required_permissions.issubset(runtime_context.permissions):
                return await fail_resume(
                    runtime_context,
                    run.id,
                    "RUN_ACTOR_ACCESS_REVOKED",
                )
            if self.action_runtime is not None:
                try:
                    runtime_context = await self._authoritative_run_context(runtime_context, run)
                except AgentHubError as error:
                    if error.status_code not in {403, 404}:
                        raise
                    return await fail_resume(
                        context,
                        run.id,
                        "RUN_ACTOR_ACCESS_REVOKED",
                    )
                required_permissions = await self._resume_required_permissions(run, approval)
                if not required_permissions.issubset(runtime_context.permissions):
                    return await fail_resume(
                        runtime_context,
                        run.id,
                        "RUN_ACTOR_ACCESS_REVOKED",
                    )
            if not await self._transition_resume_to_running(run, execution_owner_token):
                persisted = await self._load_run(runtime_context, run.id)
                normal_return = True
                return _run_result(persisted)
            recorder = RunEventRecorder(
                self.session_factory,
                workspace_id=run.workspace_id,
                run_id=run.id,
                event_wakeup=getattr(self, "event_wakeup", None),
            )
            emitter = AgentEventEmitter(
                run_id=str(run.id),
                agent_version_id=str(run.agent_version_id),
                request_id=runtime_context.request_id,
                initial_sequence=await self.event_reader.latest_sequence(
                    workspace_id=run.workspace_id, run_id=run.id
                ),
            )
            graph = _AgentRunGraph(
                self,
                runtime_context,
                run,
                execution_owner_token=execution_owner_token,
                emitter=emitter,
                event_recorder=recorder,
            )
            async with self.checkpoint_adapter.checkpointer() as checkpointer:
                latest = await checkpointer.aget_tuple(
                    self.checkpoint_adapter.config_for_run(run.workspace_id, run.id)
                )
                latest_config = getattr(latest, "config", None)
                latest_identity = (
                    latest_config.get("configurable")
                    if isinstance(latest_config, Mapping)
                    else None
                )
                resume_identity = resume.config["configurable"]
                if not isinstance(latest_identity, Mapping) or any(
                    latest_identity.get(key) != resume_identity[key]
                    for key in ("thread_id", "checkpoint_ns", "checkpoint_id")
                ):
                    raise AgentHubError(
                        "APPROVAL_CHECKPOINT_INVALID",
                        "The durable approval checkpoint changed before recovery.",
                        409,
                    )
                if resume.completed_action:
                    await verify_completed_action(
                        self.session_factory, run, approval, latest, execution_owner_token
                    )
                    # Policy already consumed the interrupt. Continue the pinned
                    # action node, which reads the durable result without a claim.
                    graph_input = None
                else:
                    command = await self._approval_resume_payload(run, approval, latest)
                    graph_input = resume_command(command)
                final_state = await graph.invoke(
                    graph_input,
                    checkpointer=checkpointer,
                    config=resume.config,
                )
            approval_payload = _approval_interrupt_payload(final_state)
            if approval_payload is not None:
                result = await self._waiting_result(
                    runtime_context,
                    run,
                    model_step_count=int(final_state.get("model_round_count", 0)),
                    tool_call_count=int(final_state.get("tool_call_count", 0)),
                    usage_records=final_state.get("usage_records", []),
                    approval_payload=approval_payload,
                    execution_owner_token=execution_owner_token,
                )
            else:
                failure_code = final_state.get("failure_code")
                status = final_state.get("run_status") or (
                    "FAILED" if failure_code else "SUCCEEDED"
                )
                result = await self._complete_run(
                    runtime_context,
                    run.id,
                    execution_owner_token=execution_owner_token,
                    status=status,
                    final_output=final_state.get("final_output") if not failure_code else None,
                    failure_code=failure_code,
                    model_step_count=graph.model_round_count,
                    tool_call_count=graph.tool_call_count,
                    usage_records=graph.usage_records,
                    turn_transcript=final_state.get("turn_transcript"),
                    turn_evidence_registry=final_state.get("turn_evidence_registry"),
                    pending_finish=graph.pending_finish,
                )
        except AgentHubError as error:
            raised = True
            if run is None:
                raise
            if runtime_context is None and error.status_code not in {403, 404}:
                raise
            if graph is not None and error.code in {
                "RUN_CANCELLED",
                "RUN_ACTOR_ACCESS_REVOKED",
                "RUN_EXECUTION_LEASE_LOST",
            }:
                # A blocked read after approval resume is still cancellable.
                # Let the locked terminal writer check claims and spend first.
                try:
                    return await self._complete_run(
                        runtime_context,
                        run.id,
                        execution_owner_token=execution_owner_token,
                        status="FAILED" if error.code == "RUN_CANCELLED" else "NEEDS_ATTENTION",
                        failure_code=error.code,
                        final_output=None,
                        model_step_count=graph.model_round_count,
                        tool_call_count=graph.tool_call_count,
                        usage_records=graph.usage_records,
                    )
                finally:
                    if recorder is not None:
                        await recorder.aclose()
            failure_code = (
                "RUN_ACTOR_ACCESS_REVOKED"
                if runtime_context is None
                else error.code
                if error.code
                in {
                    "APPROVAL_CHECKPOINT_INVALID",
                    "APPROVAL_CHECKPOINT_MISSING",
                    "APPROVAL_RESUME_MISMATCH",
                    "AGENT_HISTORY_SNAPSHOT_INVALID",
                    "WIKI_PUBLICATION_UNAVAILABLE",
                }
                else "RUN_EXECUTION_INTERRUPTED"
            )
            if runtime_context is None:
                try:
                    await asyncio.shield(fail_resume(context, run.id, failure_code))
                finally:
                    if recorder is not None:
                        await recorder.aclose()
                normal_return = True
                return _run_result(await self._load_run(context, run.id))
            if inactive_approval_request:
                if recorder is not None:
                    await recorder.aclose()
                raise
            try:
                await asyncio.shield(fail_resume(runtime_context, run.id, failure_code))
            finally:
                if recorder is not None:
                    await recorder.aclose()
            raise
        except BaseException:
            raised = True
            if recorder is not None:
                recorder._failed = True
            try:
                if runtime_context is not None and run is not None:
                    await asyncio.shield(
                        fail_resume(
                            runtime_context,
                            run.id,
                            "RUN_EXECUTION_INTERRUPTED",
                        )
                    )
            finally:
                if recorder is not None:
                    await recorder.aclose()
            raise
        finally:
            if raised is False and normal_return and recorder is not None:
                await recorder.aclose()
        if result is None:
            raise AgentHubError(
                "RUN_EXECUTION_INTERRUPTED", "The resumed run produced no terminal state.", 500
            )
        if recorder is not None:
            await recorder.aclose()
        return result

    async def _load_resume_approval(
        self,
        context: WorkspaceExecutionContext,
        run: AgentRun,
        approval_id: UUID,
    ) -> Approval:
        """Read the durable interrupt without using a missing read grant as the fence."""

        workspace_id = UUID(context.workspace_id)
        async with self.session_factory() as session:
            approval = await session.scalar(
                select(Approval).where(
                    Approval.workspace_id == workspace_id,
                    Approval.id == approval_id,
                )
            )
        if approval is None:
            raise AgentHubError(
                "APPROVAL_RESUME_MISMATCH",
                "The approval does not match the durable run.",
                409,
            )
        if approval.run_id != run.id:
            raise AgentHubError(
                "APPROVAL_RESUME_MISMATCH",
                "The approval does not belong to this durable run.",
                409,
            )
        if approval.agent_version_id != run.agent_version_id:
            raise AgentHubError(
                "APPROVAL_RESUME_MISMATCH",
                "The approval does not match the run's published version.",
                409,
            )
        return approval

    async def _load_run(self, context: WorkspaceExecutionContext, run_id: UUID) -> AgentRun:
        """Load one Run for internal lifecycle paths that already hold agent_run."""

        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun).where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    thread_scope(AgentRun.thread_id, coach_only=self.coach_only),
                    AgentRun.id == run_id,
                )
            )
        if run is None:
            raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
        return run

    @staticmethod
    def _pending_approval_interrupts(checkpoint: Any) -> list[Any]:
        pending = []
        for write in getattr(checkpoint, "pending_writes", None) or ():
            try:
                channel, value = write[1], write[2]
            except (IndexError, TypeError):
                continue
            if channel == "__interrupt__":
                pending.extend(value if isinstance(value, (list, tuple)) else (value,))
        return pending

    async def _approval_resume_payload(
        self, run: AgentRun, active: Approval, checkpoint: Any
    ) -> dict[str, Any]:
        """Freeze which decisions this particular interrupt consumes on replay."""
        pending = self._pending_approval_interrupts(checkpoint)
        payloads = interrupt_payloads({"__interrupt__": pending})
        mismatch = AgentHubError(
            "APPROVAL_RESUME_MISMATCH", "The approval checkpoint bindings do not match.", 409
        )
        # The checkpoint ID may be unchanged while pending writes have
        # changed. Recheck the policy task after claiming the transition.
        if (
            len(pending) != 1
            or len(payloads) != 1
            or not pending_approval_writes_valid(checkpoint)
            or not frozen_sources_match(run, checkpoint.checkpoint.get("channel_values"))
        ):
            raise mismatch
        payload = payloads[0]
        command: dict[str, Any] = {"approval_id": str(active.id)}
        if payload.get("approval_id") != command["approval_id"]:
            raise mismatch
        if "approval_batch" not in payload:
            return command
        bindings = payload["approval_batch"]
        if (
            not isinstance(bindings, list)
            or not bindings
            or active.proposal_round is None
            or payload.get("logical_action_id") != active.logical_action_id
        ):
            raise mismatch
        try:
            ids = [UUID(item["approval_id"]) for item in bindings]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise mismatch from None
        if ids[0] != active.id or len(set(ids)) != len(ids):
            raise mismatch
        async with self.session_factory() as session:
            rows = {
                row.id: row
                for row in await session.scalars(
                    select(Approval).where(
                        Approval.workspace_id == run.workspace_id,
                        Approval.run_id == run.id,
                        Approval.agent_version_id == run.agent_version_id,
                        Approval.proposal_round == active.proposal_round,
                        Approval.id.in_(ids),
                    )
                )
            }
        if len(rows) != len(ids) or bindings != [
            {"approval_id": str(key), "logical_action_id": rows[key].logical_action_id}
            for key in ids
        ]:
            raise mismatch
        decided = [str(key) for key in ids if rows[key].decision_status != "PENDING"]
        if str(active.id) not in decided:
            raise mismatch
        return {**command, "approval_batch": bindings, "decided_approval_ids": decided}

    async def _validate_resume_checkpoint(
        self, run: AgentRun, approval: Approval
    ) -> tuple[str | None, ResumeCheckpoint | None]:
        """Pin the active interrupt or the sole already-completed action node."""

        if self.checkpoint_adapter is None:
            return "APPROVAL_CHECKPOINT_MISSING", None
        latest_config = self.checkpoint_adapter.config_for_run(run.workspace_id, run.id)
        try:
            async with self.checkpoint_adapter.checkpointer() as checkpointer:
                checkpoint = await checkpointer.aget_tuple(latest_config)
        except Exception:
            logger.warning("approval_checkpoint_read_failed", exc_info=True)
            return "APPROVAL_CHECKPOINT_INVALID", None
        if checkpoint is None:
            return "APPROVAL_CHECKPOINT_MISSING", None
        pending = self._pending_approval_interrupts(checkpoint)
        if pending:
            try:
                payloads = interrupt_payloads({"__interrupt__": pending})
                interrupt_ids = {
                    UUID(str(payload["approval_id"]))
                    for payload in payloads
                    if payload.get("approval_id") is not None
                }
            except (KeyError, TypeError, ValueError):
                return "APPROVAL_CHECKPOINT_INVALID", None
            if (
                len(payloads) != 1
                or interrupt_ids != {approval.id}
                or run.waiting_approval_id not in (None, approval.id)
            ):
                return "APPROVAL_RESUME_MISMATCH", None
        elif (
            not run.resume_pending
            or getattr(checkpoint, "pending_writes", None) is None
            or not completed_action_matches(run, approval, checkpoint)
        ):
            return "APPROVAL_CHECKPOINT_INVALID", None
        checkpoint_data = getattr(checkpoint, "checkpoint", {})
        if not isinstance(checkpoint_data, Mapping):
            return "APPROVAL_CHECKPOINT_INVALID", None
        checkpoint_id = checkpoint_data.get("id")
        tuple_config = getattr(checkpoint, "config", None)
        tuple_configurable = (
            tuple_config.get("configurable") if isinstance(tuple_config, Mapping) else None
        )
        expected_configurable = latest_config.get("configurable")
        if (
            not isinstance(checkpoint_id, str)
            or not checkpoint_id
            or not isinstance(tuple_configurable, Mapping)
            or not isinstance(expected_configurable, Mapping)
            or tuple_configurable.get("thread_id") != expected_configurable.get("thread_id")
            or tuple_configurable.get("checkpoint_ns") != expected_configurable.get("checkpoint_ns")
            or tuple_configurable.get("checkpoint_id") != checkpoint_id
        ):
            return "APPROVAL_CHECKPOINT_INVALID", None
        checkpoint_ns = tuple_configurable["checkpoint_ns"]
        if not isinstance(checkpoint_ns, str):
            return "APPROVAL_CHECKPOINT_INVALID", None
        channels = (
            checkpoint_data.get("channel_values", {})
            if isinstance(checkpoint_data, Mapping)
            else {}
        )
        if not frozen_sources_match(run, channels):
            return "APPROVAL_CHECKPOINT_INVALID", None
        if pending and not pending_approval_writes_valid(checkpoint):
            return "APPROVAL_CHECKPOINT_INVALID", None
        try:
            await verify_history_checkpoint_binding(self.session_factory, run=run, state=channels)
        except AgentHubError as error:
            return error.code, None
        except Exception:
            logger.warning("approval_history_checkpoint_verification_failed", exc_info=True)
            return "APPROVAL_CHECKPOINT_INVALID", None
        resume_config = self.checkpoint_adapter.config_for_checkpoint(
            run.workspace_id,
            run.id,
            checkpoint_id=checkpoint_id,
            checkpoint_ns=checkpoint_ns,
        )
        return None, ResumeCheckpoint(resume_config, completed_action=not pending)

    async def _resume_required_permissions(
        self, run: AgentRun, approval: Approval
    ) -> frozenset[str]:
        """Return the exact current grants required before a resumed action can claim."""

        required = {"agent_run"}
        if approval.execution_status in {
            ApprovalExecutionStatus.SUCCEEDED,
            ApprovalExecutionStatus.FAILED,
            ApprovalExecutionStatus.UNKNOWN_OUTCOME,
        }:
            return frozenset(required)
        required.update({"workspace_read", "tool_run"})
        if approval.tool_identity in RAG_EVIDENCE_TOOL_IDENTITIES:
            # An MCP alias may share the built-in name. Re-read the published
            # revision rather than trusting a name or a checkpoint label.
            async with self.session_factory() as session:
                definition = await PublishedToolResolver(session).resolve(
                    workspace_id=run.workspace_id,
                    agent_version_id=run.agent_version_id,
                    tool_identity=approval.tool_identity,
                )
            if definition.revision_id != approval.tool_revision_id:
                raise AgentHubError(
                    "APPROVAL_RESUME_MISMATCH", "The tool revision no longer matches.", 409
                )
            if definition.source_kind is ToolSourceKind.BUILTIN:
                required.add("knowledge_run")
        return frozenset(required)

    async def _transition_resume_to_running(
        self, run: AgentRun, execution_owner_token: str | None
    ) -> bool:
        """Atomically consume WAITING_APPROVAL; return false after a racing transition."""

        async with self.session_factory() as session:
            current = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == run.workspace_id,
                    AgentRun.id == run.id,
                )
                .with_for_update()
            )
            if current is None or not resume_wait(
                current, execution_owner_token, run.waiting_approval_id, datetime.now(UTC)
            ):
                return False
            await session.commit()
            return True

    async def _fail_resume_safely(
        self,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        failure_code: str,
        *,
        execution_owner_token: str | None,
    ) -> AgentRunResult:
        """Converge a failed resume without rewriting confirmed action state."""

        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    AgentRun.id == run_id,
                )
                .with_for_update()
            )
            if run is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            if not owns_execution(run, execution_owner_token, datetime.now(UTC)):
                return _run_result(run)
            claimed_action = await session.scalar(
                select(Approval.id)
                .where(
                    Approval.workspace_id == run.workspace_id,
                    Approval.run_id == run.id,
                    Approval.execution_status.in_({"CLAIMED", "UNKNOWN_OUTCOME"}),
                )
                .limit(1)
            )
            if isinstance(claimed_action, UUID):
                failure_code = "ACTION_RECONCILIATION_REQUIRED"
            if run.status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                return _run_result(run)
            if (
                run.status == "NEEDS_ATTENTION"
                and run.failure_code
                and failure_code == "RUN_EXECUTION_INTERRUPTED"
            ):
                failure_code = run.failure_code
            if not owns_execution(run, execution_owner_token, datetime.now(UTC)):
                return _run_result(run)
            mark_terminal(run, "NEEDS_ATTENTION", failure_code, datetime.now(UTC))
            run.final_output = None
            run.event_log_complete = False
            terminal_event = await append_run_terminal_event(
                session, run, request_id=context.request_id
            )
            await session.commit()
            if terminal_event is not None:
                await self._notify_event_wakeup(run.id, sequence=terminal_event.sequence)
            await session.refresh(run)
            return _run_result(run)

    async def _restore_origin(
        self, session: AsyncSession, context: WorkspaceExecutionContext, run: AgentRun
    ) -> WorkspaceExecutionContext:
        try:
            origin = await require_governance(self.run_governance).restore_origin(
                session, workspace_id=run.workspace_id, agent_run_id=run.id, actor_id=run.created_by
            )
        except AgentHubError:
            raise
        except Exception as exc:
            raise AgentHubError(
                "EVALUATION_BINDING_UNAVAILABLE", "Cannot verify run execution origin.", 503
            ) from exc
        if origin not in {"API", "EVALUATION"}:
            raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Invalid run execution origin.", 409)
        if origin == "API" and getattr(run, "is_evaluation", False):
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        if context.execution_origin == origin:
            return context
        return context.model_copy(update={"execution_origin": origin})

    async def _initial_run_context(
        self, request_context: WorkspaceExecutionContext, run: AgentRun
    ) -> WorkspaceExecutionContext:
        """Refresh membership without expanding a caller's narrower execution scope."""
        access = await self._authoritative_run_context(request_context, run)
        permissions = access.permissions & request_context.permissions
        if "agent_run" not in permissions:
            raise AgentHubError(
                "RUN_ACTOR_ACCESS_REVOKED", "The original run actor lost access.", 403
            )
        return access.model_copy(update={"permissions": permissions})

    async def _authoritative_run_context(
        self, request_context: WorkspaceExecutionContext, run: AgentRun
    ) -> WorkspaceExecutionContext:
        """Resolve current creator grants for initial execution and approval recovery.

        Only request correlation IDs come from the caller. Neither the approver
        nor a replayed thread request can supply permissions or a new preference.
        """

        principal = PrincipalContext(
            request_id=request_context.request_id,
            trace_id=request_context.organization.principal.trace_id,
            user_id=str(run.created_by),
        )
        async with self.session_factory() as session:
            active = await session.scalar(select(User.is_active).where(User.id == run.created_by))
            if not active:
                raise AgentHubError(
                    "RUN_ACTOR_ACCESS_REVOKED", "The original run actor is no longer active.", 403
                )
            try:
                access = (
                    await TenantService().get_workspace_access(
                        session,
                        principal=principal,
                        workspace_id=run.workspace_id,
                    )
                ).context
            except AgentHubError as error:
                if error.status_code not in {403, 404}:
                    raise
                access = None
            if access is None or "agent_run" not in access.permissions:
                raise AgentHubError(
                    "RUN_ACTOR_ACCESS_REVOKED", "The original run actor lost access.", 403
                )
            access = with_run_research_profile(access, run)
            restored = await self._restore_origin(session, access, run)
            # A declared evaluation is never sufficient to grant rights. It can
            # veto an unsafe downgrade before PREPARE has written its marker.
            if (
                request_context.execution_origin == "EVALUATION"
                and restored.execution_origin != "EVALUATION"
            ):
                raise AgentHubError(
                    "EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409
                )
            return restored

    async def _allow_online_effects(
        self, session: AsyncSession, context: WorkspaceExecutionContext, run: AgentRun
    ) -> bool:
        # Cancellation can come from a plain API request, even for a bound case.
        if getattr(run, "thread_id", None) is None or context.execution_origin == "EVALUATION":
            return False
        try:
            return (await self._restore_origin(session, context, run)).execution_origin == "API"
        except AgentHubError:
            return False

    def _observe_terminal(self, context: WorkspaceExecutionContext, run: AgentRun) -> None:
        observe = getattr(self, "terminal_observer", None)
        if (
            observe is not None
            and run.thread_id is not None
            and run.status in {"SUCCEEDED", "FAILED", "CANCELLED"}
            and getattr(context, "execution_origin", "API") != "EVALUATION"
        ):
            try:
                observe(run.workspace_id, run.id)
            except Exception:
                logger.warning("online_evaluation_enqueue_failed")

    async def cancel(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        idle_proof: subscriptions.IdleProof | None = None,
    ) -> AgentRunResult:
        self._require_permission(context, "agent_run")
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    thread_scope(AgentRun.thread_id, coach_only=self.coach_only, cleanup=True),
                    AgentRun.id == run_id,
                )
                .with_for_update()
            )
            if run is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            previous_status = run.status
            claimed_action = await session.scalar(
                select(Approval.id)
                .where(
                    Approval.workspace_id == run.workspace_id,
                    Approval.run_id == run.id,
                    Approval.execution_status.in_({"CLAIMED", "UNKNOWN_OUTCOME"}),
                )
                .limit(1)
            )
            if idle_proof is not None and not await subscriptions.confirmed_locked(
                session, run, idle_proof
            ):
                return _run_result(run)
            request_cancel(
                run, claimed=isinstance(claimed_action, UUID), force=False, now=datetime.now(UTC)
            )
            if run.status in {"CANCEL_REQUESTED", "CANCELLED"}:
                await cancel_pending_in_session(session, context, run.id)
            terminal_event = None
            if previous_status != run.status:
                terminal_event = await append_run_terminal_event(
                    session, run, request_id=context.request_id
                )
            await session.commit()
            if terminal_event is not None:
                await self._notify_event_wakeup(run.id, sequence=terminal_event.sequence)
            elif previous_status != run.status and run.status == "CANCEL_REQUESTED":
                await self._notify_event_wakeup(run.id)
            if (
                previous_status != run.status
                and run.status == "CANCELLED"
                and await self._allow_online_effects(session, context, run)
            ):
                self._observe_terminal(context, run)
            result = _run_result(run)
        return result

    async def force_cancel(
        self, context: WorkspaceExecutionContext, *, run_id: UUID
    ) -> AgentRunResult:
        """Best-effort cancellation used when normal cancel fails.

        Cancels pending approvals atomically. If an action execution was already claimed/unknown,
        the run becomes NEEDS_ATTENTION (never silently cancelled over a possible side effect);
        otherwise it becomes CANCELLED.
        """
        self._require_permission(context, "agent_run")
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    thread_scope(AgentRun.thread_id, coach_only=self.coach_only),
                    AgentRun.id == run_id,
                )
                .with_for_update()
            )
            if run is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            previous_status = run.status
            claimed_action = await session.scalar(
                select(Approval.id)
                .where(
                    Approval.workspace_id == run.workspace_id,
                    Approval.run_id == run.id,
                    Approval.execution_status.in_({"CLAIMED", "UNKNOWN_OUTCOME"}),
                )
                .limit(1)
            )
            request_cancel(
                run, claimed=isinstance(claimed_action, UUID), force=True, now=datetime.now(UTC)
            )
            if previous_status == run.status and run.status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                return _run_result(run)
            await cancel_pending_in_session(session, context, run.id)
            terminal_event = await append_run_terminal_event(
                session, run, request_id=context.request_id
            )
            await session.commit()
            if terminal_event is not None:
                await self._notify_event_wakeup(run.id, sequence=terminal_event.sequence)
            if run.status == "CANCELLED" and await self._allow_online_effects(
                session, context, run
            ):
                self._observe_terminal(context, run)
            return _run_result(run)

    async def _waiting_result(
        self,
        context: WorkspaceExecutionContext,
        run: AgentRun,
        *,
        model_step_count: int,
        tool_call_count: int,
        usage_records: list[dict[str, Any]],
        approval_payload: Mapping[str, Any],
        execution_owner_token: str | None,
        event_queue: asyncio.Queue[AgentEvent | None] | None = None,
        after_sequence: int = 0,
    ) -> AgentRunResult:
        waiting_approval_id = UUID(str(approval_payload["approval_id"]))
        async with self.session_factory() as session:
            persisted = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(AgentRun.workspace_id == UUID(context.workspace_id), AgentRun.id == run.id)
                .with_for_update()
            )
            if persisted is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            if not owns_execution(persisted, execution_owner_token, datetime.now(UTC)):
                return _run_result(persisted)
            if persisted.status == "CANCEL_REQUESTED" or has_unknown_delegation(
                persisted, usage_records
            ):
                run_id = persisted.id
                await session.rollback()
                return await self._complete_run(
                    context,
                    run_id,
                    execution_owner_token=execution_owner_token,
                    status="CANCELLED",
                    final_output=None,
                    failure_code=None,
                    model_step_count=model_step_count,
                    tool_call_count=tool_call_count,
                    usage_records=usage_records,
                    event_queue=event_queue,
                    after_sequence=after_sequence,
                )
            if persisted.status not in {"RUNNING", "WAITING_APPROVAL"}:
                return _run_result(persisted)
            # A decision can commit while the graph is reaching its interrupt.
            # Recompute under the same Run lock used by the decision endpoint.
            approval = await session.scalar(
                select(Approval).where(
                    Approval.workspace_id == persisted.workspace_id,
                    Approval.run_id == persisted.id,
                    Approval.id == waiting_approval_id,
                )
            )
            if approval is None:
                raise AgentHubError("APPROVAL_CHECKPOINT_INVALID", "Approval was not found.", 409)
            if not owns_execution(persisted, execution_owner_token, datetime.now(UTC)):
                return _run_result(persisted)
            apply_approval_state(
                persisted,
                status="WAITING_APPROVAL",
                failure_code=None,
                waiting_approval_id=waiting_approval_id,
                resume_pending=(
                    approval.decision_status != "PENDING"
                    and approval.execution_status == "NOT_STARTED"
                ),
                completed_at=None,
            )
            persisted.model_step_count = model_step_count
            persisted.tool_call_count = tool_call_count
            persisted.event_log_complete = False
            for key, value in _aggregate_usage(usage_records).items():
                setattr(persisted, key, value)
            event = await append_approval_wait_event(
                session,
                persisted,
                approval,
                request_id=context.request_id,
                risk_level=approval_payload.get("risk_level"),
                after_sequence=after_sequence,
            )
            await session.commit()
            if event is not None:
                await self._notify_event_wakeup(persisted.id, sequence=event.sequence)
            if event is not None and event_queue is not None:
                await _queue_event(event_queue, event)
            return _run_result(persisted)

    async def close_unstarted_stream(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        failure_code: str = "AGENT_STREAM_CANCELLED",
    ) -> bool:
        """Fence late deliveries. A live worker or a settled Run wins the race."""
        async with run_execution_lease(
            self.session_factory,
            UUID(context.workspace_id),
            run_id,
            allowed_statuses={"RUNNING", "CANCEL_REQUESTED"},
        ) as owner:
            if owner is not None:
                await self._complete_run(
                    context,
                    run_id,
                    execution_owner_token=owner,
                    status="FAILED",
                    failure_code=failure_code,
                    final_output=None,
                    model_step_count=0,
                    tool_call_count=0,
                    usage_records=[],
                )
                # No hub/writer was started. Validate the committed terminal
                # event using the same segment-completion rules as a live hub.
                await RunEventRecorder(
                    self.session_factory, workspace_id=UUID(context.workspace_id), run_id=run_id
                ).aclose()
                return True
            return False

    async def open_stream(
        self,
        context: WorkspaceExecutionContext,
        *,
        agent_version_id: UUID,
        input_text: str,
        prepared_run: AgentRun | None = None,
        detached: bool = True,
    ) -> RunStreamHub:
        """Start a run and hand back the hub that owns it.

        Replayable runs are detached by default. A registry cannot distinguish
        abandonment from a subscriber following the durable log on a different
        replica. Only single-owner callers opt in to process-local idle expiry.
        """

        self._require_permission(context, "agent_run")
        if prepared_run is None:
            await self.preflight_stream(context, agent_version_id=agent_version_id)
            run = await self._create_run(context, agent_version_id, input_text)
        else:
            run = prepared_run
        existing_hub = self.stream_registry.get(run.id)
        if existing_hub is not None:
            return existing_hub
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue(maxsize=256)
        recorder = RunEventRecorder(
            self.session_factory,
            workspace_id=UUID(context.workspace_id),
            run_id=run.id,
            event_wakeup=getattr(self, "event_wakeup", None),
        )
        emitter = AgentEventEmitter(
            run_id=str(run.id),
            agent_version_id=str(run.agent_version_id),
            request_id=context.request_id,
            # Persist before the execution lease is released, rather than
            # waiting for the hub pump; resume may begin in another process.
            before_publish=recorder.arecord,
        )
        graph_holder: dict[str, _AgentRunGraph] = {}
        producer_started = asyncio.Event()

        async def produce() -> None:
            producer_started.set()
            await self._produce_stream(
                context,
                run,
                run.agent_version_id,
                queue,
                emitter,
                graph_holder,
            )

        producer = asyncio.create_task(produce())

        async def abort_if_active() -> None:
            if producer.done():
                if not producer.cancelled():
                    try:
                        producer.exception()
                    except Exception:
                        logger.warning("agent_stream_producer_failed", exc_info=True)
                return
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            # _produce_stream_owned closes while still fenced. Do not finalize
            # again after the lease exits. A task cancelled before it first ran
            # never acquired a lease and needs the unstarted claim path.
            if not producer_started.is_set():
                try:
                    await self.close_unstarted_stream(context, run_id=run.id)
                finally:
                    # A coroutine cancelled before its first tick never runs
                    # the producer's own queue-closing finally.
                    _close_event_queue(queue)

        hub = RunStreamHub(
            run_id=run.id,
            source=queue,
            abort=abort_if_active,
            grace_seconds=None if detached else self.stream_grace_seconds,
            recorder=recorder,
            source_persisted=True,
            on_closed=self.stream_registry.discard,
        )
        self.stream_registry.register(hub)
        hub.start()
        return hub

    async def stream(
        self,
        context: WorkspaceExecutionContext,
        *,
        agent_version_id: UUID,
        input_text: str,
        prepared_run: AgentRun | None = None,
        graceful_disconnect: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        """Run the same LangGraph execution path while publishing AgentHub events.

        Direct callers receive deterministic cancellation when their consumer
        closes. Reconnectable HTTP consumers register before reading so a
        different replica's last-leave decision cannot miss this subscription.
        """

        self._require_permission(context, "agent_run")
        hub = None
        try:
            async with subscriptions.subscription(
                self, prepared_run if graceful_disconnect else None
            ):
                hub = await self.open_stream(
                    context,
                    agent_version_id=agent_version_id,
                    input_text=input_text,
                    prepared_run=prepared_run,
                    detached=graceful_disconnect,
                )
                subscription = hub.subscribe()
                try:
                    async for event in subscription:
                        yield event
                finally:
                    await subscription.aclose()
                    if not graceful_disconnect:
                        await hub.abort_if_unwatched()
        finally:
            if hub is None and graceful_disconnect and prepared_run is not None:
                # A failed or interrupted enrollment precedes producer creation.
                await asyncio.shield(self.close_unstarted_stream(context, run_id=prepared_run.id))

    async def prepare_attach_stream(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
    ) -> AgentRun:
        """Validate read permission and run existence before opening an SSE response."""
        self._require_permission(context, "agent_run")
        return await self.get_run(context, run_id)

    async def attach_stream(
        self,
        context: WorkspaceExecutionContext,
        *,
        run_id: UUID,
        after_sequence: int = 0,
        poll_seconds: float = 0.25,
        wakeup_fallback_seconds: float = DEFAULT_WAKEUP_FALLBACK_SECONDS,
        prepared_run: AgentRun | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Follow a run that this consumer did not start.

        Replays everything after ``after_sequence`` from the durable log, then
        keeps following: from the live hub when this process owns the run, and
        otherwise by tailing ``agent_run_events`` until the run reaches a
        terminal state. Tailing an ordered, durably-stored log is what lets a
        run be followed across processes without a second delivery path --
        consumers resume using the last durable sequence they processed.
        """

        self._require_permission(context, "agent_run")
        # Reuse the read path so a run in another workspace 404s rather than
        # revealing that the id exists.
        run = prepared_run if prepared_run is not None else await self.get_run(context, run_id)
        async with (
            # A public GET supplies the authorized preflight Run, even if this
            # replica follows by DB polling without its own Redis connection.
            subscriptions.subscription(self, run, public_follow=prepared_run is not None),
            aclosing(
                self._follow_stream(
                    context,
                    run_id,
                    run.agent_version_id,
                    after_sequence,
                    poll_seconds,
                    wakeup_fallback_seconds,
                )
            ) as events,
        ):
            async for event in events:
                yield event

    async def _follow_stream(
        self,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        agent_version_id: UUID,
        after_sequence: int,
        poll_seconds: float,
        wakeup_fallback_seconds: float,
    ) -> AsyncIterator[AgentEvent]:
        workspace_id = UUID(context.workspace_id)
        cursor = after_sequence

        async def replay() -> AsyncIterator[AgentEvent]:
            nonlocal cursor
            page_limit = 500
            while True:
                events = await self.event_reader.read_after(
                    workspace_id=workspace_id,
                    run_id=run_id,
                    agent_version_id=agent_version_id,
                    after_sequence=cursor,
                    limit=page_limit,
                )
                if not events:
                    return
                for event in events:
                    cursor = event.sequence
                    if (
                        event.type == AgentEventType.RUN_FAILED
                        and event.payload.get("status") == "WAITING_APPROVAL"
                    ):
                        continue
                    yield event
                if len(events) < page_limit:
                    return

        async for event in replay():
            yield event

        hub = self.stream_registry.get(run_id)
        if hub is not None:
            live_sequence = cursor
            async for event in hub.subscribe():
                # Durable events may land between the initial replay and the
                # subscription. Never advance past that gap using a live cursor.
                if event.sequence > max(cursor, live_sequence) + 1:
                    async for persisted in replay():
                        yield persisted
                if event.sequence <= cursor:
                    continue
                if should_persist(event):
                    cursor = event.sequence
                elif event.sequence <= live_sequence:
                    continue
                live_sequence = max(live_sequence, event.sequence)
                yield event
            # The hub may have closed between the replay above and the
            # subscribe, so drain whatever landed in the gap.
            async for event in replay():
                yield event

        event_wakeup = getattr(self, "event_wakeup", None)
        if event_wakeup is not None:
            async with event_wakeup.subscribe(run_id) as subscription:
                # Drain any events committed between the initial replay and
                # subscribing to the wakeup channel so nothing is ever missed.
                async for event in replay():
                    yield event
                active_subscription = subscription
                while True:
                    if await self._run_stopped_publishing(context, run_id):
                        async for event in replay():
                            yield event
                        return
                    if active_subscription is not None:
                        try:
                            await active_subscription.wait(timeout_seconds=wakeup_fallback_seconds)
                        except WakeupDisconnectedError:
                            active_subscription = None
                    else:
                        await asyncio.sleep(poll_seconds)
                    async for event in replay():
                        yield event
        else:
            while True:
                if await self._run_stopped_publishing(context, run_id):
                    async for event in replay():
                        yield event
                    return
                await asyncio.sleep(poll_seconds)
                async for event in replay():
                    yield event

    async def _run_stopped_publishing(
        self, context: WorkspaceExecutionContext, run_id: UUID
    ) -> bool:
        async with self.session_factory() as session:
            status = await session.scalar(
                select(AgentRun.status).where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    AgentRun.id == run_id,
                )
            )
        return status in STREAM_FOLLOW_STOP_STATUSES

    @staticmethod
    def _initial_state(run: AgentRun, agent_version_id: UUID) -> AgentRunState:
        return {
            "run_id": str(run.id),
            "agent_version_id": str(agent_version_id),
            "messages": [],
            "pending_tool_calls": [],
            "proposed_tool_calls": [],
            "pre_observations": {},
            "tool_observations": [],
            "executed_observations": {},
            "model_round_count": 0,
            "tool_call_count": 0,
            "identical_call_counts": {},
            "final_output": None,
            "failure_code": None,
            "effective_knowledge_snapshots": list(run.effective_knowledge_snapshots or []),
            "effective_wiki_publications": list(run.effective_wiki_publications or []),
            "usage_records": [],
        }

    async def _produce_stream(
        self,
        context: WorkspaceExecutionContext,
        run: AgentRun,
        agent_version_id: UUID,
        queue: asyncio.Queue[AgentEvent | None],
        emitter: AgentEventEmitter,
        graph_holder: dict[str, _AgentRunGraph],
    ) -> None:
        """Run a producer and always close the consumer queue.

        A producer can fail before it has emitted a terminal event (including
        while serializing that event).  The queue close is deliberately
        non-blocking so a disconnected SSE client cannot leave the consumer
        waiting forever.
        """

        entered = False
        try:
            async with run_execution_lease(
                self.session_factory,
                UUID(context.workspace_id),
                run.id,
                allowed_statuses={"RUNNING", "CANCEL_REQUESTED"},
            ) as owner:
                entered = True
                if owner is None:
                    return
                async with subscriptions.monitor(self, context, run, owner):
                    await self._produce_stream_owned(
                        context,
                        run,
                        agent_version_id,
                        queue,
                        emitter,
                        graph_holder,
                        execution_owner_token=owner,
                    )
        except asyncio.CancelledError:
            if not entered:
                await asyncio.shield(self.close_unstarted_stream(context, run_id=run.id))
            raise
        finally:
            # Only signal EOF once the lease transaction has released the Run.
            # A second sentinel inside the lease let a subscriber reconnect or
            # a Worker leave its event loop while the owner was still present.
            _close_event_queue(queue)

    async def _produce_stream_owned(
        self,
        context,
        run,
        agent_version_id,
        queue,
        emitter,
        graph_holder,
        *,
        execution_owner_token: str,
    ) -> None:
        try:
            await self._produce_stream_body(
                context,
                run,
                agent_version_id,
                queue,
                emitter,
                graph_holder,
                execution_owner_token=execution_owner_token,
            )
        except asyncio.CancelledError:
            # Close out cancellation while ownership is still held. The lease
            # fences an unfinished graph conservatively; a known model-stream
            # close can be terminal, while _complete_run still gives claimed
            # or unknown actions precedence over ordinary cancellation.
            graph = graph_holder.get("graph")
            await asyncio.shield(
                self._complete_run(
                    context,
                    run.id,
                    execution_owner_token=execution_owner_token,
                    status="FAILED",
                    final_output=None,
                    failure_code="AGENT_STREAM_CANCELLED",
                    model_step_count=graph.model_round_count if graph else 0,
                    tool_call_count=graph.tool_call_count if graph else 0,
                    usage_records=graph.usage_records if graph else [],
                    after_sequence=emitter.sequence,
                )
            )
            raise
        except Exception:
            logger.warning("agent_stream_producer_failed", exc_info=True)
            graph = graph_holder.get("graph")
            try:
                await asyncio.shield(
                    self._complete_run(
                        context,
                        run.id,
                        execution_owner_token=execution_owner_token,
                        status="FAILED",
                        final_output=None,
                        failure_code="AGENT_STREAM_PRODUCER_FAILED",
                        model_step_count=graph.model_round_count if graph else 0,
                        tool_call_count=graph.tool_call_count if graph else 0,
                        usage_records=graph.usage_records if graph else [],
                        event_queue=queue,
                        after_sequence=emitter.sequence,
                    )
                )
            except Exception:
                logger.warning("agent_stream_terminal_persistence_failed", exc_info=True)

    async def _produce_stream_body(
        self,
        context: WorkspaceExecutionContext,
        run: AgentRun,
        agent_version_id: UUID,
        queue: asyncio.Queue[AgentEvent | None],
        emitter: AgentEventEmitter,
        graph_holder: dict[str, _AgentRunGraph],
        *,
        execution_owner_token: str,
    ) -> None:
        graph: _AgentRunGraph | None = None
        state = self._initial_state(run, agent_version_id)
        final_state = state
        try:
            await _queue_event(
                queue,
                await emitter.emit(
                    AgentEventType.RUN_STARTED,
                    {"status": "RUNNING", "model_step_count": 0, "tool_call_count": 0},
                ),
            )
            context = await self._initial_run_context(context, run)
            if not await self._frozen_wiki_publications_intact(run):
                raise AgentHubError(
                    "WIKI_PUBLICATION_UNAVAILABLE",
                    "The frozen Wiki publication is no longer available.",
                    409,
                )
            graph = _AgentRunGraph(
                self,
                context,
                run,
                mode="stream",
                execution_owner_token=execution_owner_token,
                emitter=emitter,
                event_queue=queue,
            )
            graph_holder["graph"] = graph
            final_state = await self._invoke_graph(graph, state, run)
            approval_payload = _approval_interrupt_payload(final_state)
            if approval_payload is not None:
                await self._waiting_result(
                    context,
                    run,
                    model_step_count=int(final_state.get("model_round_count", 0)),
                    tool_call_count=int(final_state.get("tool_call_count", 0)),
                    usage_records=final_state.get("usage_records", []),
                    approval_payload=approval_payload,
                    execution_owner_token=execution_owner_token,
                    event_queue=queue,
                    after_sequence=emitter.sequence,
                )
                return
            failure_code = final_state.get("failure_code")
            status = final_state.get("run_status") or ("FAILED" if failure_code else "SUCCEEDED")
            final_output = final_state.get("final_output") if not failure_code else None
        except asyncio.CancelledError:
            if graph is not None:
                await graph.close_active_model_stream()
            raise
        except AgentHubError as error:
            failure_code = error.code
            status = (
                "NEEDS_ATTENTION"
                if failure_code
                in {
                    "RUN_ACTOR_ACCESS_REVOKED",
                    "RUN_EXECUTION_LEASE_LOST",
                    "WIKI_PUBLICATION_UNAVAILABLE",
                }
                else "FAILED"
            )
            final_output = None
        except ModelGatewayError as error:
            failure_code = error.code.value
            status = "FAILED"
            final_output = None
        except Exception:
            logger.warning("agent_stream_failed", exc_info=True)
            failure_code = "AGENT_RUN_FAILED"
            status = "FAILED"
            final_output = None
        await self._complete_run(
            context,
            run.id,
            execution_owner_token=execution_owner_token,
            status=status,
            final_output=final_output,
            failure_code=failure_code,
            model_step_count=graph.model_round_count if graph else 0,
            tool_call_count=graph.tool_call_count if graph else 0,
            usage_records=graph.usage_records if graph else [],
            turn_transcript=final_state.get("turn_transcript") if status == "SUCCEEDED" else None,
            turn_evidence_registry=(
                final_state.get("turn_evidence_registry") if status == "SUCCEEDED" else None
            ),
            pending_finish=graph.pending_finish if graph else None,
            event_queue=queue,
            after_sequence=emitter.sequence,
        )

    async def get_run(self, context: WorkspaceExecutionContext, run_id: UUID) -> AgentRun:
        self._require_permission(context, "workspace_read")
        async with self.session_factory() as session:
            # A plain read. This is the read path -- the detail endpoint, the
            # step listing and every reconnecting stream follower go through it
            # -- and taking a row lock here makes readers queue behind the
            # worker that is still writing status, usage and output. Locking
            # belongs to the mutation paths that actually change the row.
            run = await session.scalar(
                select(AgentRun).where(
                    AgentRun.workspace_id == UUID(context.workspace_id),
                    thread_scope(AgentRun.thread_id, coach_only=self.coach_only),
                    AgentRun.id == run_id,
                )
            )
            if run is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            return run

    async def preflight_stream(
        self, context: WorkspaceExecutionContext, *, agent_version_id: UUID
    ) -> None:
        """Validate stream authorization and workspace scope before returning HTTP 200."""
        self._require_permission(context, "agent_run")
        try:
            workspace_id = UUID(context.workspace_id)
        except (TypeError, ValueError):
            raise AgentHubError(
                "AUTHENTICATION_REQUIRED", "Authentication is required.", 401
            ) from None
        async with self.session_factory() as session:
            version = await session.scalar(
                select(AgentVersion).where(
                    AgentVersion.workspace_id == workspace_id,
                    AgentVersion.id == agent_version_id,
                )
            )
            if version is None:
                raise AgentHubError(
                    "AGENT_VERSION_NOT_FOUND", "The published agent version was not found.", 404
                )

    async def prepare_stream(
        self,
        context: WorkspaceExecutionContext,
        *,
        agent_version_id: UUID,
        input_text: str,
        thread_id: UUID | None = None,
        thread_turn_id: UUID | None = None,
        reconnectable: bool = False,
    ) -> AgentRun:
        """Validate and persist the Run before the HTTP streaming response starts."""

        await self.preflight_stream(context, agent_version_id=agent_version_id)
        return await self._create_run(
            context,
            agent_version_id,
            input_text,
            thread_id=thread_id,
            thread_turn_id=thread_turn_id,
            reconnectable=reconnectable,
        )

    async def list_steps(self, context: WorkspaceExecutionContext, run_id: UUID) -> list[RunStep]:
        await self.get_run(context, run_id)
        async with self.session_factory() as session:
            result = await session.scalars(
                select(RunStep)
                # The agent_run API projection otherwise returns all step metadata.
                # Keep evaluation digests and Coach presentation receipts private
                # even for full run readers. Only the scoped Coach GET projects them.
                .options(
                    with_expression(
                        RunStep.safe_metadata,
                        RunStep.safe_metadata.op("-")("evaluation_visible_evidence")
                        .op("-")("ui_status_v1")
                        .op("-")("ui_delivery")
                        .op("-")("presentation_v1"),
                    )
                )
                .where(
                    RunStep.workspace_id == UUID(context.workspace_id),
                    RunStep.agent_run_id == run_id,
                    # Internal subscription state is not a graph step.
                    ~((RunStep.sequence_number == 0) & (RunStep.kind == "GUARD")),
                )
                .order_by(RunStep.sequence_number)
            )
            return list(result)

    async def _create_run(
        self,
        context: WorkspaceExecutionContext,
        agent_version_id: UUID,
        input_text: str,
        *,
        execution_overrides: AgentRunExecutionOverrides | None = None,
        thread_id: UUID | None = None,
        thread_turn_id: UUID | None = None,
        turn_session: AsyncSession | None = None,
        reconnectable: bool = False,
    ) -> AgentRun:
        try:
            workspace_id = UUID(context.workspace_id)
            created_by = UUID(str(context.user_id))
        except (TypeError, ValueError):
            raise AgentHubError(
                "AUTHENTICATION_REQUIRED", "Authentication is required.", 401
            ) from None
        if (thread_id is None) != (thread_turn_id is None):
            raise AgentHubError(
                "THREAD_TURN_BINDING_INVALID",
                "A thread turn and its thread must be supplied together.",
                422,
            )
        if thread_turn_id is not None and input_text is None:
            raise AgentHubError(
                "THREAD_TURN_BINDING_INVALID",
                "A thread-bound run requires input text.",
                422,
            )
        if turn_session is not None and thread_turn_id is None:
            raise AgentHubError(
                "THREAD_TURN_BINDING_INVALID", "A submission transaction requires a Turn.", 422
            )
        # The outer submission owns commit/rollback when it just inserted
        # the Turn. Standalone callers retain their own short transaction.
        owner = self.session_factory() if turn_session is None else nullcontext(turn_session)
        async with owner as session:
            turn = None
            budgeted_turn = False
            if thread_id is not None and thread_turn_id is not None:
                if self.thread_protection is None:
                    raise AgentHubError(
                        "THREAD_PROTECTION_UNAVAILABLE", "Thread protection is not configured.", 503
                    )
                await self.thread_protection.lock_run_scope(
                    session, workspace_id=workspace_id, thread_id=thread_id
                )
                turn = await self._validate_thread_turn_binding(
                    session,
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                    thread_turn_id=thread_turn_id,
                    input_text=input_text,
                )
            if turn is not None and thread_id is not None:
                if turn.agent_version_id is not None and turn.agent_version_id != agent_version_id:
                    raise AgentHubError(
                        "THREAD_TURN_BINDING_INVALID",
                        "The requested version does not match the version recorded for the turn.",
                        409,
                    )
                budget = execution_overrides.case_budget if execution_overrides else None
                can_execute = (
                    "evaluation_run" in context.permissions and execution_overrides is not None
                )
                budgeted_turn = await self.thread_protection.require_run_creation(
                    session,
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                    executor_id=created_by if can_execute else None,
                    client_token=turn.client_token,
                    user_input=turn.user_input,
                    input_hash=turn.input_hash,
                    agent_version_id=agent_version_id,
                    case_id=budget.case_id if budget is not None else None,
                    turn_index=getattr(budget, "turn_index", None),
                )
                if turn.agent_run_id is not None:
                    legacy_run = await session.scalar(
                        select(AgentRun).where(
                            AgentRun.workspace_id == workspace_id,
                            AgentRun.id == turn.agent_run_id,
                            AgentRun.thread_id == thread_id,
                            AgentRun.thread_turn_id == thread_turn_id,
                        )
                    )
                    if legacy_run is None:
                        raise AgentHubError(
                            "THREAD_TURN_BINDING_INVALID",
                            "The turn's existing run binding is inconsistent.",
                            409,
                        )
                    if (
                        legacy_run.agent_version_id != agent_version_id
                        or legacy_run.input_text != input_text
                        or (budgeted_turn and legacy_run.created_by != created_by)
                    ):
                        raise AgentHubError(
                            "THREAD_TURN_BINDING_INVALID",
                            "The turn's existing run does not match the request.",
                            409,
                        )
                    return legacy_run
                existing = await self._load_run_for_turn(
                    session,
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                    thread_turn_id=thread_turn_id,
                    agent_version_id=agent_version_id,
                    input_text=input_text,
                    turn_agent_run_id=getattr(turn, "agent_run_id", None),
                )
                if existing is not None:
                    if budgeted_turn and existing.created_by != created_by:
                        raise AgentHubError(
                            "THREAD_TURN_BINDING_INVALID", "The Run executor does not match.", 409
                        )
                    # Recover a pre-upgrade crash between Run and backlink.
                    turn.agent_run_id = existing.id
                    if turn_session is None:
                        await session.commit()
                        await session.refresh(existing)
                    return existing
            version = await session.scalar(
                select(AgentVersion).where(
                    AgentVersion.workspace_id == workspace_id,
                    AgentVersion.id == agent_version_id,
                )
            )
            if version is None:
                raise AgentHubError(
                    "AGENT_VERSION_NOT_FOUND", "The published agent version was not found.", 404
                )
            if turn is not None and thread_id is not None:
                thread_agent_id = await session.scalar(
                    select(AgentThread.agent_id).where(
                        AgentThread.workspace_id == workspace_id,
                        AgentThread.id == thread_id,
                    )
                )
                if thread_agent_id != version.agent_id:
                    raise AgentHubError(
                        "THREAD_TURN_BINDING_INVALID",
                        "The agent version does not belong to the thread's agent.",
                        422,
                    )
            if canonical_json_hash(version.resolved_spec) != version.resolved_spec_hash:
                raise AgentHubError(
                    "AGENT_VERSION_INTEGRITY_ERROR",
                    "The published agent version is invalid.",
                    422,
                )
            published_hash = version.resolved_spec_hash
            spec = None
            try:
                spec = parse_frozen_agent_spec(version.resolved_spec, workspace_id=workspace_id)
                if version.spec_schema_version != version.resolved_spec.get("spec_schema_version"):
                    raise AgentHubError(
                        "AGENT_VERSION_INTEGRITY_ERROR",
                        "The published agent version schema is inconsistent.",
                        422,
                    )
            except AgentHubError as error:
                if error.code != "AGENT_VERSION_MODEL_BINDING_INVALID":
                    raise
                # Preserve durable failed-run history for malformed historical specs; the
                # prepare phase will return the same safe binding error without executing.
                effective_snapshots = []
                effective_wiki_publications = []
                spec = None
            else:
                if execution_overrides is None:
                    effective_snapshots = await self._resolve_effective_snapshots(
                        session, context, spec
                    )
                    effective_wiki_publications = await self._resolve_effective_wiki_publications(
                        session, context, spec
                    )
                else:
                    effective_snapshots = await self._validate_frozen_execution_snapshots(
                        session, context, spec, execution_overrides
                    )
                    effective_wiki_publications = await self._validate_frozen_execution_wiki(
                        session, context, spec, execution_overrides
                    )
            run = AgentRun(
                workspace_id=workspace_id,
                agent_version_id=agent_version_id,
                thread_id=thread_id,
                thread_turn_id=thread_turn_id,
                input_text=input_text,
                research_profile=context.research_profile,
                created_by=created_by,
                resolved_spec_hash=published_hash,
                is_evaluation=(
                    budgeted_turn
                    or getattr(context, "execution_origin", "API") == "EVALUATION"
                    or (
                        execution_overrides is not None
                        and execution_overrides.require_evaluation_origin
                    )
                ),
                effective_knowledge_snapshots=effective_snapshots,
                effective_wiki_publications=effective_wiki_publications,
            )
            turn_agent_run_id = turn.agent_run_id if turn is not None else None
            session.add(run)
            try:
                if (
                    reconnectable
                    and thread_id is None
                    and not run.is_evaluation
                    and callable(getattr(self.event_wakeup, "record_idle", None))
                ):
                    await session.flush()
                    session.add(subscriptions.admission_guard(run))
                if (
                    execution_overrides is None
                    and not run.is_evaluation
                    and await session.get(SupportPilotBudget, workspace_id) is not None
                ):
                    await session.flush()
                    await require_governance(self.run_governance).bind_pilot(session, run, spec)
                # Formal experiments and pre-existing runs never adopt a user's
                # mutable preference. Opt-in belongs to a new ordinary run.
                if execution_overrides is None and not run.is_evaluation:
                    preference = await session.get(ApprovalPreference, (workspace_id, created_by))
                    if preference is not None and preference.level != "MANUAL":
                        await session.flush()
                        session.add(PersonalApprovalRun(workspace_id=workspace_id, run_id=run.id))
                if execution_overrides is not None and execution_overrides.case_budget is not None:
                    await session.flush()
                    await execution_overrides.case_budget.create_run_account(session, run)
                if turn is not None:
                    await session.flush()
                    turn.agent_run_id = run.id
                    await session.flush()
                    await session.execute(
                        update(AgentThread)
                        .where(
                            AgentThread.workspace_id == workspace_id,
                            AgentThread.id == thread_id,
                        )
                        .values(updated_at=datetime.now(UTC))
                    )
                if turn_session is not None:
                    return run
                await session.commit()
            except IntegrityError as error:
                if turn_session is not None:
                    # Never roll back or retry a caller's transaction here.
                    raise
                if turn is None or not self._is_thread_turn_unique_violation(error):
                    raise
                await session.rollback()
                winner = await self._load_run_for_turn(
                    session,
                    workspace_id=workspace_id,
                    thread_id=thread_id,
                    thread_turn_id=thread_turn_id,
                    agent_version_id=agent_version_id,
                    input_text=input_text,
                    turn_agent_run_id=turn_agent_run_id,
                )
                if winner is None:
                    raise
                if budgeted_turn and winner.created_by != created_by:
                    raise AgentHubError(
                        "THREAD_TURN_BINDING_INVALID", "The Run executor does not match.", 409
                    ) from error
                return winner
            await session.refresh(run)
            return run

    async def _validate_thread_turn_binding(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        thread_id: UUID,
        thread_turn_id: UUID,
        input_text: str,
    ) -> ThreadTurn:
        turn = await session.scalar(
            select(ThreadTurn)
            .where(
                ThreadTurn.workspace_id == workspace_id,
                thread_scope(ThreadTurn.thread_id, coach_only=self.coach_only),
                ThreadTurn.id == thread_turn_id,
            )
            .with_for_update()
        )
        if (
            turn is None
            or turn.thread_id != thread_id
            or turn.user_input != input_text
            or turn.legacy_recovery_required
        ):
            raise AgentHubError(
                "THREAD_TURN_BINDING_INVALID",
                "The run input does not match the supplied thread turn.",
                422,
            )
        return turn

    async def _load_run_for_turn(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        thread_id: UUID,
        thread_turn_id: UUID,
        agent_version_id: UUID,
        input_text: str,
        turn_agent_run_id: UUID | None = None,
    ) -> AgentRun | None:
        winner = await session.scalar(
            select(AgentRun).where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.thread_id == thread_id,
                AgentRun.thread_turn_id == thread_turn_id,
            )
        )
        if winner is None:
            return None
        if turn_agent_run_id is not None and turn_agent_run_id != winner.id:
            raise AgentHubError(
                "THREAD_TURN_BINDING_INVALID",
                "The turn and stable run bindings disagree.",
                409,
            )
        if winner.agent_version_id != agent_version_id or winner.input_text != input_text:
            raise AgentHubError(
                "THREAD_TURN_BINDING_INVALID",
                "The existing run does not match the supplied thread turn.",
                409,
            )
        return winner

    @staticmethod
    def _is_thread_turn_unique_violation(error: IntegrityError) -> bool:
        diag = getattr(error.orig, "diag", None)
        if getattr(diag, "constraint_name", None) == "uq_agent_runs_thread_turn":
            return True
        detail = str(diag or error)
        return "uq_agent_runs_thread_turn" in detail

    async def _validate_frozen_execution_snapshots(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        spec: FrozenAgentSpec,
        overrides: AgentRunExecutionOverrides,
    ) -> list[dict[str, str]]:
        bindings = list(spec.knowledge_bindings)
        snapshots = [dict(item) for item in overrides.effective_knowledge_snapshots]
        if len(bindings) != len(snapshots):
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "Frozen knowledge bindings do not match the published agent version.",
                409,
            )
        workspace_id = UUID(context.workspace_id)
        # Experiment snapshots are sorted by KB, which v1 did not publish.
        # Consume every original pin exactly once in the normalized order.
        legacy = bool(bindings) and all(b.knowledge_base_id is None for b in bindings)
        if legacy:
            pins = {str(b.snapshot_id): b for b in bindings if b.binding_mode == "PINNED"}
            try:
                bindings = [pins.pop(str(item["snapshot_id"])) for item in snapshots]
            except KeyError:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "Frozen snapshots do not match the published pins.",
                    409,
                ) from None
            seen_bases: set[UUID] = set()
        validated: list[dict[str, str]] = []
        for binding, frozen in zip(bindings, snapshots, strict=True):
            try:
                knowledge_base_id = UUID(str(frozen["knowledge_base_id"]))
                snapshot_id = UUID(str(frozen["snapshot_id"]))
                snapshot_hash = str(frozen.get("snapshot_hash") or frozen["snapshot_content_hash"])
                if (
                    "snapshot_content_hash" in frozen
                    and frozen["snapshot_content_hash"] != snapshot_hash
                ):
                    raise ValueError("conflicting frozen snapshot hashes")
            except (KeyError, TypeError, ValueError):
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "Frozen knowledge snapshot identity is invalid.",
                    409,
                ) from None
            if not legacy and binding.knowledge_base_id != knowledge_base_id:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "Frozen knowledge workspace binding is inconsistent.",
                    409,
                )
            if str(frozen.get("binding_mode", "")) != binding.binding_mode:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "Frozen knowledge binding mode is inconsistent.",
                    409,
                )
            snapshot = await session.scalar(
                select(KnowledgeSnapshot)
                .execution_options(populate_existing=legacy)
                .where(
                    KnowledgeSnapshot.workspace_id == workspace_id,
                    KnowledgeSnapshot.knowledge_base_id == knowledge_base_id,
                    KnowledgeSnapshot.id == snapshot_id,
                )
            )
            if snapshot is None or snapshot.content_hash != snapshot_hash:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "The frozen knowledge snapshot is no longer valid.",
                    409,
                )
            if binding.binding_mode == "PINNED" and binding.snapshot_id != snapshot_id:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "The pinned knowledge snapshot changed.",
                    409,
                )
            if binding.binding_mode == "PINNED" and binding.snapshot_hash != snapshot_hash:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "The pinned knowledge snapshot hash changed.",
                    409,
                )
            if legacy:
                try:
                    if (
                        snapshot.workspace_id != workspace_id
                        or snapshot.knowledge_base_id != knowledge_base_id
                        or snapshot.id != snapshot_id
                        or knowledge_base_id in seen_bases
                    ):
                        raise ValueError
                    await KnowledgeSnapshotService()._resolved(session, snapshot)
                except (AgentHubError, ValueError):
                    raise AgentHubError(
                        "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                        "The pinned knowledge snapshot membership is invalid.",
                        409,
                    ) from None
                seen_bases.add(knowledge_base_id)
            validated.append(
                {
                    "knowledge_base_id": str(knowledge_base_id),
                    "snapshot_id": str(snapshot_id),
                    "snapshot_hash": snapshot_hash,
                }
            )
        return validated

    @staticmethod
    async def _resolve_effective_snapshots(
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        spec: FrozenAgentSpec,
    ) -> list[dict[str, str]]:
        if not spec.knowledge_bindings:
            return []
        run_context = context.model_copy(
            update={"permissions": context.permissions | frozenset({"knowledge_run"})}
        )
        service = KnowledgeSnapshotService()
        effective: list[dict[str, str]] = []
        for binding in spec.knowledge_bindings:
            if binding.binding_mode == "LATEST":
                if binding.knowledge_base_id is None:
                    raise AgentHubError(
                        "AGENT_VERSION_INTEGRITY_ERROR",
                        "The published knowledge binding is invalid.",
                        422,
                    )
                resolved = await service.resolve_snapshot(
                    session,
                    run_context,
                    binding.knowledge_base_id,
                    "LATEST",
                )
                effective.append(
                    {
                        "knowledge_base_id": str(binding.knowledge_base_id),
                        "snapshot_id": str(resolved.snapshot_id),
                        "snapshot_hash": resolved.content_hash,
                    }
                )
                continue
            if binding.snapshot_id is None or binding.snapshot_hash is None:
                raise AgentHubError(
                    "AGENT_VERSION_INTEGRITY_ERROR",
                    "The published knowledge binding is invalid.",
                    422,
                )
            if binding.knowledge_base_id is None:
                effective.append(
                    {
                        "snapshot_id": str(binding.snapshot_id),
                        "snapshot_hash": binding.snapshot_hash,
                    }
                )
                continue
            resolved = await service.resolve_snapshot(
                session,
                run_context,
                binding.knowledge_base_id,
                binding.snapshot_id,
            )
            if resolved.content_hash != binding.snapshot_hash:
                raise AgentHubError(
                    "AGENT_VERSION_INTEGRITY_ERROR",
                    "The published knowledge binding is invalid.",
                    422,
                )
            effective.append(
                {
                    "knowledge_base_id": str(binding.knowledge_base_id),
                    "snapshot_id": str(binding.snapshot_id),
                    "snapshot_hash": binding.snapshot_hash,
                }
            )
        return effective

    @staticmethod
    async def _resolve_effective_wiki_publications(
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        spec: FrozenAgentSpec,
    ) -> list[dict[str, str]]:
        """Freeze the version's Wiki binding onto a new run.

        The published binding is already resolved (publish froze LATEST), so
        this verifies the publication still exists under its frozen hash and
        carries no revoked source. A revoked publication refuses the new run
        outright instead of binding something the run cannot read.
        """

        binding = spec.wiki_binding
        if binding is None:
            return []
        wiki_context = context.model_copy(
            update={"permissions": context.permissions | frozenset({"knowledge_run"})}
        )
        publication = await session.scalar(
            select(WikiCompilation).where(
                WikiCompilation.workspace_id == UUID(context.workspace_id),
                WikiCompilation.knowledge_base_id == binding.knowledge_base_id,
                WikiCompilation.id == binding.wiki_publication_id,
            )
        )
        if (
            publication is None
            or publication.status != "PUBLISHED"
            or publication.content_hash != binding.publication_hash
        ):
            raise AgentHubError(
                "AGENT_VERSION_INTEGRITY_ERROR",
                "The published Wiki binding is invalid.",
                422,
            )
        await _assert_wiki_publication_not_revoked(session, wiki_context, publication)
        return [
            {
                "knowledge_base_id": str(binding.knowledge_base_id),
                "binding_mode": binding.binding_mode,
                "wiki_publication_id": str(binding.wiki_publication_id),
                "publication_hash": binding.publication_hash,
            }
        ]

    @staticmethod
    async def _validate_frozen_execution_wiki(
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        spec: FrozenAgentSpec,
        overrides: AgentRunExecutionOverrides,
    ) -> list[dict[str, str]]:
        """Replay-time validation of the evaluation worker's frozen publications."""

        binding = spec.wiki_binding
        frozen = [dict(item) for item in overrides.effective_wiki_publications]
        if binding is None:
            if frozen:
                raise AgentHubError(
                    "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    "Frozen Wiki bindings do not match the published agent version.",
                    409,
                )
            return []
        if len(frozen) != 1:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "Frozen Wiki bindings do not match the published agent version.",
                409,
            )
        item = frozen[0]
        workspace_id = UUID(context.workspace_id)
        try:
            knowledge_base_id = UUID(str(item["knowledge_base_id"]))
            publication_id = UUID(str(item["wiki_publication_id"]))
            publication_hash = str(item["publication_hash"])
            binding_mode = str(item["binding_mode"])
        except (KeyError, TypeError, ValueError):
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "Frozen Wiki publication identity is invalid.",
                409,
            ) from None
        if (
            knowledge_base_id != binding.knowledge_base_id
            or publication_id != binding.wiki_publication_id
            or publication_hash != binding.publication_hash
            or binding_mode != binding.binding_mode
        ):
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "Frozen Wiki publication does not match the published binding.",
                409,
            )
        publication = await session.scalar(
            select(WikiCompilation).where(
                WikiCompilation.workspace_id == workspace_id,
                WikiCompilation.knowledge_base_id == knowledge_base_id,
                WikiCompilation.id == publication_id,
            )
        )
        if (
            publication is None
            or publication.status != "PUBLISHED"
            or publication.content_hash != publication_hash
        ):
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The frozen Wiki publication is no longer valid.",
                409,
            )
        wiki_context = context.model_copy(
            update={"permissions": context.permissions | frozenset({"knowledge_run"})}
        )
        await _assert_wiki_publication_not_revoked(session, wiki_context, publication)
        return [
            {
                "knowledge_base_id": str(knowledge_base_id),
                "binding_mode": binding_mode,
                "wiki_publication_id": str(publication_id),
                "publication_hash": publication_hash,
            }
        ]

    async def _frozen_wiki_publications_intact(self, run: AgentRun) -> bool:
        """Integrity-only replay check: each frozen publication still resolves.

        Source revocation after the run was created is historical semantics and
        keeps the run going; a publication that no longer matches its frozen
        hash means the run's binding cannot be honoured at all, which is a
        NEEDS_ATTENTION condition rather than something to replace silently.
        """

        publications = list(run.effective_wiki_publications or [])
        if not publications:
            return True
        async with self.session_factory() as session:
            for item in publications:
                try:
                    knowledge_base_id = UUID(str(item["knowledge_base_id"]))
                    publication_id = UUID(str(item["wiki_publication_id"]))
                    publication_hash = str(item["publication_hash"])
                except (KeyError, TypeError, ValueError):
                    return False
                publication = await session.scalar(
                    select(WikiCompilation).where(
                        WikiCompilation.workspace_id == run.workspace_id,
                        WikiCompilation.knowledge_base_id == knowledge_base_id,
                        WikiCompilation.id == publication_id,
                    )
                )
                if (
                    publication is None
                    or publication.status != "PUBLISHED"
                    or publication.content_hash != publication_hash
                ):
                    return False
        return True

    async def _append_step(
        self,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        sequence_number: int,
        *,
        kind: str,
        status: str,
        safe_metadata: Mapping[str, Any] | None = None,
        dispatch_scope: str | None = None,
        coach_view: dict | None = None,
    ) -> None:
        async with self.session_factory() as session:
            if kind == "PREPARE" and getattr(context, "execution_origin", "API") == "EVALUATION":
                safe_metadata = {**(safe_metadata or {}), "evaluation": True}
            session.add(
                RunStep(
                    workspace_id=UUID(context.workspace_id),
                    agent_run_id=run_id,
                    sequence_number=sequence_number,
                    kind=kind,
                    status=status,
                    safe_metadata=dict(safe_metadata or {}),
                    coach_view=coach_view,
                )
            )
            if (
                kind in {"MODEL", "AUXILIARY_MODEL"}
                and getattr(context, "execution_origin", "API") == "EVALUATION"
            ):
                metadata = dict(safe_metadata or {})
                provider = str(metadata.get("provider") or "").lower()
                inference_origin = metadata.get("inference_origin")
                if not inference_origin:
                    if provider in {"fake", "scripted", "mock", "deterministic"}:
                        inference_origin = "MOCK"
                    elif provider:
                        inference_origin = "REAL_REMOTE"
                    else:
                        inference_origin = "UNKNOWN"
                await require_governance(self.run_governance).record_model_attempt(
                    session,
                    workspace_id=UUID(context.workspace_id),
                    run_id=run_id,
                    actor_id=UUID(str(context.user_id)),
                    dispatch_scope=dispatch_scope,
                    sequence_number=sequence_number,
                    kind=kind,
                    status=status,
                    actor_role=metadata.get("actor_role", "AGENT"),
                    inference_origin=inference_origin,
                )
            await session.commit()

    async def _complete_run(
        self,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        *,
        status: str,
        final_output: str | None,
        failure_code: str | None,
        model_step_count: int,
        tool_call_count: int,
        usage_records: list[dict[str, Any]],
        execution_owner_token: str | None = None,
        turn_transcript: list[Any] | None = None,
        turn_evidence_registry: dict[str, Any] | None = None,
        pending_finish: Mapping[str, Any] | None = None,
        event_queue: asyncio.Queue[AgentEvent | None] | None = None,
        after_sequence: int = 0,
    ) -> AgentRunResult:
        async with self.session_factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(AgentRun.workspace_id == UUID(context.workspace_id), AgentRun.id == run_id)
                .with_for_update()
            )
            if run is None:
                raise AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)
            # A late provider reply must not replace a lease reconciliation
            # event, its usage projection, or its retained child checkpoints.
            if execution_owner_token is not None:
                if (
                    not owns_execution(run, execution_owner_token, datetime.now(UTC))
                    or run.status == "NEEDS_ATTENTION"
                ):
                    return _run_result(run)
            elif getattr(run, "execution_owner", None) is not None:
                return _run_result(run)
            effective_status = status
            effective_output = final_output
            effective_failure = failure_code
            claim = await session.scalar(
                select(Approval.id)
                .where(
                    Approval.workspace_id == run.workspace_id,
                    Approval.run_id == run.id,
                    Approval.execution_status.in_({"CLAIMED", "UNKNOWN_OUTCOME"}),
                )
                .limit(1)
            )
            # A parent deadline can bypass observation. A cancelled physical
            # child send still has an unknown outcome even without a budget ledger.
            # A child may have published its checkpoint before the read node
            # returned its usage patch (including a lost tool reply).
            unknown_child = has_unknown_delegation(run, usage_records)
            uncertain = (
                status == "NEEDS_ATTENTION"
                or _is_uncertain_action_failure(failure_code)
                or isinstance(claim, UUID)
            )
            if (
                not uncertain
                and not unknown_child
                and run.status in {"SUCCEEDED", "FAILED", "CANCELLED"}
            ):
                return _run_result(run)
            budget_unknown = False
            if (
                getattr(self, "model_attempt_budget_factory", None) is not None
                or await session.get(SupportPilotRun, (run.workspace_id, run.id)) is not None
            ):
                budget_unknown = (
                    await session.scalar(
                        select(RunBudgetAttempt.id)
                        .where(
                            RunBudgetAttempt.workspace_id == run.workspace_id,
                            RunBudgetAttempt.run_id == run.id,
                            RunBudgetAttempt.attempt_kind.in_(("MAIN_MODEL", "RETRY", "FALLBACK")),
                            RunBudgetAttempt.status == "UNKNOWN_OUTCOME",
                        )
                        .limit(1)
                    )
                ) is not None
            if uncertain:
                effective_status = "NEEDS_ATTENTION"
                effective_output = None
                effective_failure = (
                    "ACTION_RECONCILIATION_REQUIRED"
                    if failure_code in {None, "RUN_CANCELLED"}
                    else failure_code
                )
            elif unknown_child:
                effective_status = "NEEDS_ATTENTION"
                effective_output = None
                effective_failure = "UNKNOWN_OUTCOME"
            elif budget_unknown:
                # Financial uncertainty does not invalidate a returned answer,
                # but the Run remains visible for reconciliation.
                effective_status = "NEEDS_ATTENTION"
                effective_failure = "RUN_BUDGET_RECONCILIATION_REQUIRED"
            elif run.status in {"CANCELLED", "NEEDS_ATTENTION"}:
                effective_status = run.status
                effective_output = run.final_output
                effective_failure = run.failure_code
            elif run.status == "CANCEL_REQUESTED":
                if status == "NEEDS_ATTENTION" or _is_uncertain_action_failure(failure_code):
                    effective_status = "NEEDS_ATTENTION"
                    effective_output = None
                    effective_failure = failure_code or "ACTION_RECONCILIATION_REQUIRED"
                else:
                    effective_status = "CANCELLED"
                    effective_output = None
                    effective_failure = None
            if execution_owner_token is not None and not owns_execution(
                run, execution_owner_token, datetime.now(UTC)
            ):
                return _run_result(run)
            mark_terminal(run, effective_status, effective_failure, datetime.now(UTC))
            # An uncertain child may still need its receipts after the parent
            # stops. Do not erase them merely because the graph has returned.
            if effective_status != "NEEDS_ATTENTION" or not (
                unknown_child or _is_uncertain_action_failure(effective_failure)
            ):
                run.subtask_checkpoints = None
            if effective_status == "CANCELLED":
                await cancel_pending_in_session(session, context, run.id)
            run.event_log_complete = False
            run.final_output = effective_output
            previous_rounds = getattr(run, "model_step_count", 0) or 0
            run.model_step_count = max(model_step_count, previous_rounds)
            run.tool_call_count = max(tool_call_count, getattr(run, "tool_call_count", 0) or 0)
            if (
                effective_status == "SUCCEEDED"
                and turn_transcript is None
                and turn_evidence_registry
                and run.thread_turn_id
            ):
                proof = seal_sources(
                    run, run.thread_turn_id, run.input_text, turn_evidence_registry
                )
                if (
                    run.thread_history_evidence_registry is not None
                    and run.thread_history_evidence_registry != proof
                ):
                    raise AgentHubError(
                        "AGENT_HISTORY_SNAPSHOT_INVALID", "History sources changed.", 409
                    )
                run.thread_history_evidence_registry = proof
            if (
                effective_status == "SUCCEEDED"
                and turn_transcript is not None
                and run.thread_turn_id
            ):
                try:
                    transcript = build_turn_transcript(
                        # asyncpg may return UUID subclasses; normalize at the
                        # persistence boundary to the transcript's exact type.
                        run_id=UUID(str(run.id)),
                        turn_id=UUID(str(run.thread_turn_id)),
                        messages=turn_transcript,
                    )
                    if (
                        transcript.messages[0].content != run.input_text
                        or transcript.messages[-1].content != effective_output
                        or sum(len(message.tool_calls) for message in transcript.messages)
                        != run.tool_call_count
                    ):
                        raise ValueError("turn transcript does not match run")
                    payload = transcript.to_payload()
                except (TypeError, ValueError):
                    # The business outcome is already determined; leave the
                    # source unavailable rather than inventing a transcript.
                    logger.warning("thread_history_transcript_unavailable")
                else:
                    if (
                        run.thread_history_transcript is not None
                        and run.thread_history_transcript != payload
                    ):
                        raise AgentHubError(
                            "AGENT_HISTORY_SNAPSHOT_INVALID",
                            "The completed turn transcript changed.",
                            409,
                        )
                    run.thread_history_transcript = payload
                    try:
                        evidence = visible_evidence_registry(
                            transcript.messages, turn_evidence_registry or {}
                        )
                        if evidence != (turn_evidence_registry or {}):
                            raise ValueError("thread evidence does not match the turn")
                        if (
                            len(
                                json.dumps(evidence, ensure_ascii=False, allow_nan=False).encode(
                                    "utf-8"
                                )
                            )
                            > MAX_ENCODED_BYTES
                        ):
                            raise ValueError("thread evidence exceeds the storage bound")
                    except (AgentHubError, TypeError, ValueError):
                        logger.warning("thread_history_evidence_unavailable")
                    else:
                        if (
                            run.thread_history_evidence_registry is not None
                            and run.thread_history_evidence_registry != evidence
                        ):
                            raise AgentHubError(
                                "AGENT_HISTORY_SNAPSHOT_INVALID",
                                "The completed turn evidence changed.",
                                409,
                            )
                        run.thread_history_evidence_registry = evidence
            # Abort before restoring the checkpoint has no new usage evidence;
            # it must not erase spend already persisted by an earlier segment.
            if usage_records or previous_rounds == 0:
                for key, value in _aggregate_usage(usage_records).items():
                    setattr(run, key, value)
            existing_finish = (
                await session.scalar(
                    select(RunStep)
                    .where(
                        RunStep.workspace_id == run.workspace_id,
                        RunStep.agent_run_id == run.id,
                        RunStep.kind == "FINISH",
                    )
                    .order_by(RunStep.sequence_number)
                    .limit(1)
                )
                if pending_finish is not None
                else None
            )
            if pending_finish is not None and existing_finish is None:
                latest_sequence = await session.scalar(
                    select(func.max(RunStep.sequence_number)).where(
                        RunStep.workspace_id == run.workspace_id,
                        RunStep.agent_run_id == run.id,
                    )
                )
                safe_metadata = pending_finish.get("safe_metadata")
                if not isinstance(safe_metadata, Mapping):
                    safe_metadata = {}
                session.add(
                    RunStep(
                        workspace_id=run.workspace_id,
                        agent_run_id=run.id,
                        sequence_number=int(latest_sequence or 0) + 1,
                        kind="FINISH",
                        status=effective_status,
                        safe_metadata={
                            **dict(safe_metadata),
                            "status": effective_status,
                            "error_code": effective_failure,
                        },
                    )
                )
            online = await self._allow_online_effects(session, context, run)
            if (
                online
                and getattr(self, "memory_writer", None) is not None
                and effective_status == "SUCCEEDED"
                and run.thread_id is not None
                and await session.get(SupportPilotBudget, run.workspace_id) is None
            ):
                # Commit a durable dispatch intent with the successful Run.
                # The unique key makes a repeated completion harmless and
                # preserves any worker-owned state already attached to it.
                await session.execute(
                    pg_insert(MemoryExtractionJob)
                    .values(
                        workspace_id=run.workspace_id,
                        agent_run_id=run.id,
                        status="PENDING",
                    )
                    .on_conflict_do_nothing(index_elements=["workspace_id", "agent_run_id"])
                )
            event = await append_run_terminal_event(
                session, run, request_id=context.request_id, after_sequence=after_sequence
            )
            await session.commit()
            if event is not None:
                await self._notify_event_wakeup(run.id, sequence=event.sequence)
            if event is not None and event_queue is not None:
                await _queue_event(event_queue, event)
            await session.refresh(run)
            if online and await session.get(SupportPilotBudget, run.workspace_id) is None:
                self._observe_terminal(context, run)
                await self._enqueue_memory_extraction(context, run)
            return AgentRunResult(
                run_id=run.id,
                agent_version_id=run.agent_version_id,
                status=run.status,
                final_output=run.final_output,
                failure_code=run.failure_code,
                model_step_count=run.model_step_count,
                tool_call_count=run.tool_call_count,
                total_input_tokens=run.total_input_tokens,
                total_output_tokens=run.total_output_tokens,
                total_tokens=run.total_tokens,
                total_cached_tokens=run.total_cached_tokens,
                total_cost_amount=run.total_cost_amount,
                cost_currency=run.cost_currency,
            )

    async def _enqueue_memory_extraction(
        self, context: WorkspaceExecutionContext, run: AgentRun
    ) -> None:
        """The one place every execution path finishes a run.

        ``ThreadService.submit_turn`` runs in process, ``/runs/stream`` may hand
        off to a worker, and a resumed approval takes a third route; the only
        thing all of them share is that they end here, after the status is
        committed. The successful thread Run and its ``PENDING`` extraction
        intent were committed together before this method is called. A queue
        failure or process exit here is therefore recoverable by the
        reconciler; this method remains best-effort and never fails the Run.

        Only successful thread turns are worth extracting from: a Playground
        run has no thread to remember for, and a failed run has no answer. The
        published version's ``long_term_memory`` switch is deliberately *not*
        checked here -- the worker re-checks it against the database, so a
        stale or replayed message cannot make an agent learn something it was
        not configured to learn. Nothing in this method may fail a run that has
        already succeeded, hence the bare except.
        """

        queue = self.memory_writer
        if (
            queue is None
            or run.thread_id is None
            or run.status != "SUCCEEDED"
            or context.execution_origin == "EVALUATION"
        ):
            return
        try:
            await queue.enqueue(
                workspace_id=run.workspace_id,
                run_id=run.id,
                request_id=context.request_id,
            )
        except Exception:
            logger.warning("memory_extraction_enqueue_failed")

    @staticmethod
    def _require_permission(context: WorkspaceExecutionContext, permission: str) -> None:
        if permission not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
