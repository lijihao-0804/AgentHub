"""The _AgentRunGraph state machine: one run, node by node."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import select

from packages.agent_runtime.adapters.langgraph import (
    approval_interrupt,
    compile_agent_graph,
)
from packages.agent_runtime.events import AgentEvent, AgentEventEmitter, AgentEventType
from packages.agent_runtime.evidence_registry import (
    RAG_EVIDENCE_TOOL_IDENTITIES,
)
from packages.agent_runtime.mcp_hooks import MANIFEST_KEY, mcp_call_scope, restore_mcp_result
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.run_limits import repeating_rounds, wall_budget
from packages.agent_runtime.runtime_domains import domain_policies
from packages.agent_runtime.runtime_graph_history import _RuntimeGraphHistoryMixin
from packages.agent_runtime.runtime_graph_inference import (
    _memory_delivery_metadata as _memory_delivery_metadata,
)
from packages.agent_runtime.runtime_graph_inference import _retain_admission as _retain_admission
from packages.agent_runtime.runtime_graph_inference import _RuntimeGraphInferenceMixin
from packages.agent_runtime.runtime_graph_observation import _RuntimeGraphObservationMixin
from packages.agent_runtime.runtime_graph_preparation import _RuntimeGraphPreparationMixin
from packages.agent_runtime.runtime_graph_reads import _RuntimeGraphReadsMixin
from packages.agent_runtime.runtime_graph_summary import (
    SUMMARY_GOAL_CONTRACT_VERSION as SUMMARY_GOAL_CONTRACT_VERSION,
)
from packages.agent_runtime.runtime_graph_summary import (
    SUMMARY_HISTORICAL_CONTEXT_GOAL as SUMMARY_HISTORICAL_CONTEXT_GOAL,
)
from packages.agent_runtime.runtime_graph_summary import (
    _build_summary_input_context as _build_summary_input_context,
)
from packages.agent_runtime.runtime_graph_summary import (
    _permission_snapshot as _permission_snapshot,
)
from packages.agent_runtime.runtime_graph_summary import (
    _RuntimeGraphSummaryMixin,
)
from packages.agent_runtime.runtime_graph_summary import (
    _summary_candidates as _summary_candidates,
)
from packages.agent_runtime.runtime_graph_summary import (
    _summary_final_view_budget as _summary_final_view_budget,
)
from packages.agent_runtime.runtime_graph_summary import (
    _summary_source_row_matches as _summary_source_row_matches,
)
from packages.agent_runtime.runtime_graph_summary import (
    _summary_source_scope as _summary_source_scope,
)
from packages.agent_runtime.runtime_graph_summary import (
    _summary_target_budget as _summary_target_budget,
)
from packages.agent_runtime.runtime_graph_summary import (
    _thread_turn_messages as _thread_turn_messages,
)
from packages.agent_runtime.runtime_projection import (
    AgentRunState,
    _approval_state_facts,
    _approval_tool_result,
    _queue_event,
    _safe_end_span,
    _safe_start_span,
    _safe_step_metadata,
)
from packages.approvals import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    canonicalize_arguments,
    compute_logical_action_id,
)
from packages.approvals.models import Approval
from packages.control_plane.rbac import (
    APPROVE_ACTION,
    MANAGE_RELEASE,
    ORGANIZATION_MANAGE,
    RECONCILE_ACTION,
    RUN_ACTION,
    WORKSPACE_ADMIN,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.core.execution_context.dispatch import (
    DispatchFence,
    bind_action_claim,
    bind_dispatch_fence,
    current_dispatch_fence,
)
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.model_gateway.contracts import (
    ModelStreamEvent,
    ModelToolCall,
)
from packages.observability.instrumentation import langgraph_span
from packages.observability.timing import mark_visible_text
from packages.tools.actions import ActionExecutionResult, ActionExecutionStatus, WriteDispatchFence
from packages.tools.contracts import (
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolResultStatus,
    ToolSourceKind,
)
from packages.tools.dispatch_policy import ClaimedReadFence
from packages.tools.policy import ToolPolicy, ToolPolicyDecision
from packages.tools.projections import argument_summary

if TYPE_CHECKING:
    from packages.agent_runtime.runtime_service import AgentRunService

logger = logging.getLogger(__name__)

_Proposal = tuple[dict[str, Any], ToolDefinition, Approval]

# This allowlist applies only after human approval. Delegation still requires
# APPROVE_ACTION at execution. Operational and unknown grants stay mandatory.
_RECEIPT_ADMIN_GRANTS = frozenset(
    {ORGANIZATION_MANAGE, WORKSPACE_ADMIN, APPROVE_ACTION, RECONCILE_ACTION, MANAGE_RELEASE}
)
# Earlier reads may have been removed from the prompt by context admission.
_PROTECTED_RECEIPT_CONTEXT = (
    "physical_read_count",
    "memory_ids",
    "planned_memory_hash",
    "history_exchange_ids",
    "legacy_history_run_ids",
    "history_search_run_ids",
    "history_result_proofs",
    "history_checkpoint_binding",
    "summary_boundary",
    "summary_revision_binding",
    "turn_evidence_registry",
    "rag_evidence_registry",
    "working_state",
    "research_sessions",
    "offloaded_tool_outputs",
    "staged_tool_artifacts",
    "analysis_table_sources",
    "pre_observations",
    "executed_observations",
    "tool_observations",
)


class _AgentRunGraph(
    _RuntimeGraphObservationMixin,
    _RuntimeGraphReadsMixin,
    _RuntimeGraphInferenceMixin,
    _RuntimeGraphPreparationMixin,
    _RuntimeGraphHistoryMixin,
    _RuntimeGraphSummaryMixin,
):
    def __init__(
        self,
        service: AgentRunService,
        context: WorkspaceExecutionContext,
        run: AgentRun,
        *,
        mode: str = "sync",
        execution_owner_token: str | None = None,
        emitter: AgentEventEmitter | None = None,
        event_queue: asyncio.Queue[AgentEvent | None] | None = None,
        event_recorder=None,
    ) -> None:
        self.service = service
        self.context = context
        self.run = run
        self.execution_owner_token = execution_owner_token
        self.sequence = 0
        self.mode = mode
        self.emitter = emitter
        self.event_queue = event_queue
        self.event_recorder = event_recorder
        self.active_model_stream: AsyncIterator[ModelStreamEvent] | None = None
        self._cancel_requested_emitted = False
        self.model_round_count = 0
        self.tool_call_count = 0
        self.usage_records: list[dict[str, Any]] = []
        self.pending_finish: dict[str, Any] | None = None
        self._model_visible_text_emitted = False
        self._active_approval_id: UUID | None = None
        self._active_logical_action_id: str | None = None

    async def invoke(
        self,
        initial: AgentRunState | Any,
        *,
        checkpointer: Any | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> AgentRunState:
        async with self.service.session_factory() as session:
            latest_sequence = await session.scalar(
                select(RunStep.sequence_number)
                .where(
                    RunStep.workspace_id == UUID(self.context.workspace_id),
                    RunStep.agent_run_id == self.run.id,
                )
                .order_by(RunStep.sequence_number.desc())
                .limit(1)
            )
            self.sequence = int(latest_sequence or 0)
            remaining = await wall_budget(session, self.run)
        return await self._invoke_with_limit(initial, checkpointer, config, remaining)

    async def _invoke_with_limit(self, initial, checkpointer, config, remaining) -> AgentRunState:
        if remaining == 0:
            return await self._wall_limit_exceeded()
        deadline = asyncio.timeout(remaining)
        try:
            async with deadline:
                result = await self._invoke_nodes(initial, checkpointer, config)
                if not deadline.expired():
                    return result
        except TimeoutError:
            if not deadline.expired():
                raise
        return await self._wall_limit_exceeded()

    async def _wall_limit_exceeded(self) -> AgentRunState:
        await self.close_active_model_stream()
        unknown = self._active_approval_id is not None
        if unknown:
            try:
                await self._complete_claim(
                    self._active_approval_id,
                    getattr(self, "_active_logical_action_id", None),
                    status=ApprovalExecutionStatus.UNKNOWN_OUTCOME,
                    failure_code="ACTION_OUTCOME_UNKNOWN",
                    safe_failure_message="Execution exceeded the Run deadline.",
                )
            except Exception:
                # CLAIMED remains fenced for the reconciliation task.
                logger.warning("deadline_approval_reconciliation_required")
        result: AgentRunState = {
            "run_status": "NEEDS_ATTENTION" if unknown else "FAILED",
            "failure_code": "ACTION_RECONCILIATION_REQUIRED" if unknown else "AGENT_WALL_TIMEOUT",
            "tool_call_count": max(self.tool_call_count, self.run.tool_call_count or 0),
            "model_round_count": max(self.model_round_count, self.run.model_step_count or 0),
            "usage_records": self.usage_records,
        }
        await self.finish(result)
        return result

    async def _invoke_nodes(self, initial, checkpointer, config) -> AgentRunState:
        self._checkpoint_active = checkpointer is not None
        graph = compile_agent_graph(
            AgentRunState,
            nodes={
                "prepare": self.prepare,
                "summary": self.summary,
                "model": self.model,
                "tool_proposal": self.tool_proposal,
                "policy": self.policy,
                "read_execute": self.read_execute,
                "action_execute": self.action_execute,
                "observation": self.observation,
                "finish": self.finish,
            },
            edges=(
                ("__START__", "prepare"),
                ("read_execute", "observation"),
                ("finish", "__END__"),
            ),
            conditional_edges={
                "prepare": self.after_prepare,
                "summary": self.after_summary,
                "model": self.after_model,
                "tool_proposal": self.after_proposal,
                "policy": self.after_policy,
                "action_execute": self.after_actions,
                "observation": self.after_observation,
            },
            checkpointer=checkpointer,
        )
        # Summary admission reads the exact preceding checkpoint through a
        # separate connection. Commit each boundary before its next node runs.
        with langgraph_span():
            result = await graph.ainvoke(
                initial, config=config, durability="sync" if checkpointer is not None else None
            )
        # A new graph instance resumes durable state. Its local counters must
        # also reflect earlier rounds, including paths that finish without
        # another model call.
        self.model_round_count = int(result.get("model_round_count", 0))
        self.tool_call_count = int(result.get("tool_call_count", 0))
        self.usage_records = list(result.get("usage_records", []))
        if self.pending_finish is None:
            try:
                final_state = graph.get_state(config or {})
                has_next = bool(final_state.next)
            except Exception:
                has_next = True
            if not has_next:
                failure_code = result.get("failure_code")
                status = result.get("run_status") or ("FAILED" if failure_code else "SUCCEEDED")
                self.pending_finish = {
                    "status": status,
                    "safe_metadata": _safe_step_metadata(
                        {
                            "status": status,
                            "error_code": failure_code,
                            "model_round": result.get("model_round_count", 0),
                            "tool_count": result.get("tool_call_count", 0),
                        }
                    ),
                }
        return result

    async def _emit(self, event_type: AgentEventType, data: Mapping[str, Any]) -> None:
        if self.emitter is None or (self.event_queue is None and self.event_recorder is None):
            return
        if event_type is AgentEventType.MESSAGE_DELTA and data.get("delta"):
            mark_visible_text()
        event = await self.emitter.emit(event_type, data)
        if self.event_recorder is not None:
            await self.event_recorder.arecord(event)
        if self.event_queue is not None:
            await _queue_event(self.event_queue, event)

    async def close_active_model_stream(self) -> None:
        stream = self.active_model_stream
        self.active_model_stream = None
        if stream is None:
            return
        close = getattr(stream, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:
                logger.warning("agent_model_stream_close_failed", exc_info=True)

    async def tool_proposal(self, state: AgentRunState) -> dict[str, Any]:
        stopped = await self._stop_if_requested()
        if stopped is not None:
            return stopped
        response = state.get("model_response")
        if response is None:
            return {"failure_code": "AGENT_MODEL_EMPTY_RESPONSE"}
        runtime = state["runtime"]
        calls: list[dict[str, Any]] = []
        counts = dict(state.get("identical_call_counts", {}))
        total_calls = state.get("tool_call_count", 0)
        for index, call in enumerate(response.tool_calls):
            name = call.name if isinstance(call, ModelToolCall) else ""
            arguments = call.arguments if isinstance(call, ModelToolCall) else None
            stable_id = (
                call.provider_tool_call_id
                if isinstance(call, ModelToolCall) and call.provider_tool_call_id
                else f"call-{state['model_round_count']}-{index}"
            )
            valid = bool(name) and isinstance(arguments, Mapping)
            normalized_arguments = dict(arguments) if isinstance(arguments, Mapping) else {}
            if any(previous["tool_call_id"] == stable_id for previous in calls):
                await self.step("GUARD", "FAILED", {"error_code": "MODEL_BAD_RESPONSE"})
                return {"failure_code": "MODEL_BAD_RESPONSE"}
            rewrite_meta = domain_policies(getattr(self, "service", None)).research.rewrite(
                state, getattr(self, "run", None), name, normalized_arguments, calls
            )
            item = {
                "name": name,
                "arguments": normalized_arguments,
                "tool_call_id": stable_id,
                "invalid_code": None if valid else "TOOL_ARGUMENT_INVALID",
                "proposal_ordinal": index,
            }
            calls.append(item)
            await self._emit(
                AgentEventType.TOOL_REQUESTED,
                {
                    "tool_call_id": stable_id,
                    "tool_identity": name,
                    "arguments_summary": argument_summary(normalized_arguments),
                    **({"parameter_rewrite": rewrite_meta} if rewrite_meta is not None else {}),
                },
            )
            if valid:
                signature = canonical_json_hash({"tool": name, "arguments": normalized_arguments})
                counts[signature] = counts.get(signature, 0) + 1
                if counts[signature] > runtime["max_identical_calls"]:
                    await self.step(
                        "GUARD", "FAILED", {"error_code": "AGENT_IDENTICAL_TOOL_CALL_LIMIT"}
                    )
                    return {
                        "failure_code": "AGENT_IDENTICAL_TOOL_CALL_LIMIT",
                        "tool_call_count": total_calls + len(response.tool_calls),
                    }
        recent = list(state.get("recent_tool_rounds", []))
        if (repetitions := runtime.get("tool_loop_repetitions")) and calls:
            recent.append(
                canonical_json_hash(
                    [
                        {
                            "tool": item["name"],
                            "arguments": item["arguments"],
                            "error": item["invalid_code"],
                        }
                        for item in calls
                    ]
                )
            )
            recent = recent[-4 * repetitions :]
            if repeating_rounds(recent, repetitions):
                await self.step("GUARD", "FAILED", {"error_code": "AGENT_TOOL_LOOP_DETECTED"})
                return {
                    "failure_code": "AGENT_TOOL_LOOP_DETECTED",
                    "tool_call_count": total_calls + len(calls),
                }
        if total_calls + len(calls) > runtime["max_tool_calls"]:
            await self.step("GUARD", "FAILED", {"error_code": "AGENT_MAX_TOOL_CALLS_EXCEEDED"})
            return {
                "failure_code": "AGENT_MAX_TOOL_CALLS_EXCEEDED",
                "tool_call_count": total_calls + len(calls),
            }
        self.tool_call_count = total_calls + len(calls)
        await self.step(
            "TOOL_PROPOSAL",
            "SUCCEEDED",
            {
                "tool_count": len(calls),
                "tool_identities": [item["name"] for item in calls],
                "tool_call_ids": [item["tool_call_id"] for item in calls],
                # Content-free argument identity: the evaluation platform can match
                # arguments without ever reading the argument text.  The hash is
                # canonical JSON, so key order cannot change it.
                "arguments_hashes": [
                    canonical_json_hash(dict(item["arguments"])) for item in calls
                ],
            },
        )
        return {
            # Evaluation drivers bind a single expected decision per interrupt.
            "approval_batch_version": (
                0 if getattr(self.context, "execution_origin", "API") == "EVALUATION" else 1
            ),
            "proposed_tool_calls": calls,
            "pending_tool_calls": calls,
            "identical_call_counts": counts,
            "recent_tool_rounds": recent,
            "tool_call_count": total_calls + len(calls),
        }

    async def policy(self, state: AgentRunState) -> dict[str, Any]:
        stopped = await self._stop_if_requested()
        if stopped is not None:
            return stopped
        definitions = state["tool_definitions"]
        allowed: list[dict[str, Any]] = []
        action_calls: list[dict[str, Any]] = []
        batch = state.get("approval_batch_version") == 1
        human: list[_Proposal] = []
        if batch and len(state.get("pending_tool_calls", [])) > 1:
            # Reject a malformed later proposal before committing earlier requests.
            for call in state["pending_tool_calls"]:
                definition = definitions.get(call["name"])
                if call["invalid_code"] or definition is None:
                    continue
                if ToolPolicy.decide(definition) == ToolPolicyDecision.REQUIRE_APPROVAL:
                    try:
                        canonicalize_arguments(call["arguments"], definition.input_schema)
                    except ValueError:
                        await self.step("POLICY", "FAILED", {"error_code": "TOOL_ARGUMENT_INVALID"})
                        return {"failure_code": "TOOL_ARGUMENT_INVALID"}
        pre_observations: dict[str, ToolResult] = {}
        for index, call in enumerate(state.get("pending_tool_calls", [])):
            call_id = call["tool_call_id"]
            if call["invalid_code"]:
                pre_observations[call_id] = ToolResult.failure(
                    "TOOL_ARGUMENT_INVALID", "The tool arguments are invalid."
                )
                continue
            definition = definitions.get(call["name"])
            if definition is None:
                pre_observations[call_id] = ToolResult.failure(
                    "UNKNOWN_TOOL", "The requested tool is not published for this agent."
                )
                continue
            decision = ToolPolicy.decide(definition)
            if decision is ToolPolicyDecision.REQUIRE_APPROVAL:
                refusal = await domain_policies(self.service).support.before_approval_async(
                    self, definition, call["arguments"]
                )
                if refusal is not None:
                    pre_observations[call_id] = refusal
                    continue
                if self.service.approval_service is None or self.service.checkpoint_adapter is None:
                    await self.step(
                        "POLICY",
                        "FAILED",
                        {
                            "policy_decision": decision.value,
                            "error_code": "TOOL_APPROVAL_NOT_AVAILABLE",
                        },
                    )
                    return {"failure_code": "TOOL_APPROVAL_NOT_AVAILABLE"}
                try:
                    approval = await self.service.approval_service.create_or_get(
                        self.context,
                        run_id=self.run.id,
                        owner=getattr(self, "execution_owner_token", None),
                        agent_version_id=self.run.agent_version_id,
                        tool_revision_id=definition.revision_id,
                        tool_identity=definition.identity,
                        arguments=call["arguments"],
                        input_schema=definition.input_schema,
                        proposal_ordinal=state.get("model_round_count", 0) * 1000 + index,
                        definition=definition,
                    )
                except ValueError:
                    await self.step("POLICY", "FAILED", {"error_code": "TOOL_ARGUMENT_INVALID"})
                    return {"failure_code": "TOOL_ARGUMENT_INVALID"}
                if getattr(approval, "decision_source", None) == "DELEGATED":
                    # A committed delegated decision has no human checkpoint to
                    # consume on replay. Execution still requires the usual claim.
                    await self._emit(
                        AgentEventType.APPROVAL_RESOLVED,
                        {
                            "approval_id": str(approval.id),
                            "decision_status": approval.decision_status,
                            "execution_status": approval.execution_status,
                            "failure_code": approval.failure_code,
                        },
                    )
                    if approval.decision_status == ApprovalDecisionStatus.APPROVED:
                        action_calls.append({"call": call, "approval_id": str(approval.id)})
                    elif approval.decision_status == ApprovalDecisionStatus.DENIED:
                        pre_observations[call_id] = ToolResult.failure(
                            "TOOL_APPROVAL_DENIED",
                            "The action was not approved.",
                            **_approval_state_facts(approval),
                        )
                    else:
                        raise AgentHubError(
                            "APPROVAL_DECISION_INVALID", "The delegated decision is invalid.", 409
                        )
                    continue
                human.append((call, definition, approval))
                if not batch:
                    # Old pending writes consume exactly one resume per human proposal.
                    waiting = await self._await_approvals(
                        human, action_calls, pre_observations, batched=False
                    )
                    if waiting is not None:
                        return waiting
                    human.clear()
                continue
            allowed.append(call)
        if human:
            waiting = await self._await_approvals(
                human, action_calls, pre_observations, batched=True
            )
            if waiting is not None:
                return waiting
            # Delegated and human calls share the original proposal ordering.
            order = {call["tool_call_id"]: i for i, call in enumerate(state["pending_tool_calls"])}
            action_calls.sort(key=lambda item: order[item["call"]["tool_call_id"]])
        await self.step(
            "POLICY",
            "SUCCEEDED",
            {
                "policy_decision": ToolPolicyDecision.ALLOW_AUTO.value,
                "tool_count": len(allowed),
            },
        )
        return {
            "pending_tool_calls": allowed,
            "pre_observations": pre_observations,
            "executed_observations": {},
            "action_calls": action_calls,
        }

    async def _await_approvals(
        self,
        proposals: list[_Proposal],
        action_calls: list[dict[str, Any]],
        pre_observations: dict[str, ToolResult],
        *,
        batched: bool,
    ) -> dict[str, Any] | None:
        # LangGraph replays interrupts positionally. Advance only by the decision
        # snapshot carried in each recorded resume, never by today's database state.
        remaining = proposals
        while remaining:
            _, definition, approval = remaining[0]
            bindings = [
                {"approval_id": str(row.id), "logical_action_id": row.logical_action_id}
                for _, _, row in remaining
            ]
            if approval.decision_status == ApprovalDecisionStatus.PENDING:
                await self.step(
                    "APPROVAL_WAIT",
                    "WAITING",
                    {
                        "approval_id": str(approval.id),
                        "tool_count": len(remaining),
                        "tool_identities": [item[1].identity for item in remaining],
                        "policy_decision": ToolPolicyDecision.REQUIRE_APPROVAL.value,
                    },
                )
            approval_wait_started = time.perf_counter()
            approval_wait_span = await _safe_start_span(
                self.service.trace_sink,
                "approval.wait",
                {
                    "workspace_id": self.context.workspace_id,
                    "run_id": str(self.run.id),
                    "approval_id": str(approval.id),
                    "logical_action_id": approval.logical_action_id,
                    "tool_identity": approval.tool_identity,
                    "decision_status": str(approval.decision_status),
                    "execution_status": str(approval.execution_status),
                },
            )
            await _safe_end_span(
                approval_wait_span,
                {
                    "workspace_id": self.context.workspace_id,
                    "run_id": str(self.run.id),
                    "approval_id": str(approval.id),
                    "logical_action_id": approval.logical_action_id,
                    "tool_identity": approval.tool_identity,
                    "decision_status": str(approval.decision_status),
                    "execution_status": str(approval.execution_status),
                    "latency_ms": round((time.perf_counter() - approval_wait_started) * 1000, 3),
                },
                status="ok",
                failure_code=None,
            )
            resume = approval_interrupt(
                {
                    "approval_id": str(approval.id),
                    "logical_action_id": approval.logical_action_id,
                    "tool_identity": approval.tool_identity,
                    "risk_level": definition.risk_level.value,
                    **({"approval_batch": bindings} if batched else {}),
                    "decision_status": approval.decision_status,
                    "execution_status": approval.execution_status,
                }
            )
            if not isinstance(resume, Mapping):
                return {
                    "approval_required": {
                        "approval_id": str(approval.id),
                        "logical_action_id": approval.logical_action_id,
                    }
                }
            try:
                approval_id = UUID(str(resume.get("approval_id")))
            except (TypeError, ValueError) as exc:
                raise AgentHubError(
                    "APPROVAL_RESUME_MISMATCH",
                    "The approval resume identity is invalid.",
                    409,
                ) from exc
            if approval_id != approval.id:
                raise AgentHubError(
                    "APPROVAL_RESUME_MISMATCH",
                    "The approval resume identity does not match the durable interrupt.",
                    409,
                )
            if resume.get("logical_action_id") not in {
                None,
                approval.logical_action_id,
            }:
                raise AgentHubError(
                    "APPROVAL_RESUME_MISMATCH",
                    "The approval logical action does not match the durable interrupt.",
                    409,
                )
            if not batched:
                break
            decided = resume.get("decided_approval_ids")
            if (
                resume.get("approval_batch") != bindings
                or not isinstance(decided, list)
                or not all(isinstance(key, str) for key in decided)
                or str(approval.id) not in decided
                or not set(decided).issubset(item["approval_id"] for item in bindings)
            ):
                raise AgentHubError(
                    "APPROVAL_RESUME_MISMATCH", "The approval round does not match.", 409
                )
            remaining = [item for item in remaining if str(item[2].id) not in decided]

        # The resume controls interrupt order only. Authorize each action anew
        # against its durable decision, version, tool and canonical arguments.
        for call, definition, approval in proposals:
            call_id = call["tool_call_id"]
            current = await self.service._load_resume_approval(self.context, self.run, approval.id)
            if (
                current.run_id != self.run.id
                or current.logical_action_id != approval.logical_action_id
                or (batched and current.id != approval.id)
                or (
                    batched
                    and current.canonical_args_hash != canonical_json_hash(call["arguments"])
                )
                or current.agent_version_id != self.run.agent_version_id
                or current.tool_identity != definition.identity
                or current.tool_revision_id != definition.revision_id
            ):
                raise AgentHubError(
                    "APPROVAL_RESUME_MISMATCH",
                    "The approval binding does not match the durable tool request.",
                    409,
                )
            if current.decision_status == ApprovalDecisionStatus.PENDING:
                raise AgentHubError(
                    "APPROVAL_RESUME_MISMATCH", "The approval is still pending.", 409
                )
            await self._emit(
                AgentEventType.APPROVAL_RESOLVED,
                {
                    "approval_id": str(current.id),
                    "decision_status": current.decision_status,
                    "execution_status": current.execution_status,
                    "failure_code": current.failure_code,
                },
            )
            if current.decision_status != ApprovalDecisionStatus.APPROVED:
                approval_facts = _approval_state_facts(current)
                pre_observations[call_id] = ToolResult.failure(
                    "TOOL_APPROVAL_DENIED",
                    "The action was not approved.",
                    **approval_facts,
                )
                continue
            action_calls.append({"call": call, "approval_id": str(current.id)})
        return None

    async def action_execute(self, state: AgentRunState) -> dict[str, Any]:
        # Governed reads may use the same billed selector as ordinary reads.
        # Preserve its usage even if another action in this batch stops the run.
        model_step = await self._auxiliary_receipt_step(
            state, (item["call"] for item in state.get("action_calls", []))
        )
        with capture_auxiliary_model_calls(
            allow_unpriced=state.get("runtime", {}).get("max_cost_micro_usd") is None
        ) as auxiliary:
            try:
                action_state = {
                    **state,
                    "offloaded_tool_outputs": dict(state.get("offloaded_tool_outputs", {})),
                }
                update = await self._execute_claimed_tools(action_state)
                if action_state["offloaded_tool_outputs"]:
                    update.setdefault(
                        "offloaded_tool_outputs", action_state["offloaded_tool_outputs"]
                    )
            finally:
                self.usage_records = [*state.get("usage_records", []), *auxiliary.records]
        await self._record_auxiliary_attempts(auxiliary.records, model_step)
        return {**update, "usage_records": self.usage_records}

    async def _execute_claimed_tools(self, state: AgentRunState) -> dict[str, Any]:
        stopped = await self._stop_if_requested()
        if stopped is not None:
            return stopped
        if self.service.action_runtime is None or self.service.approval_service is None:
            return {"failure_code": "ACTION_RUNTIME_NOT_CONFIGURED"}
        executed: dict[str, ToolResult] = {}
        logical_action_ids: list[str] = []
        action_results: list[dict[str, Any]] = []
        consumed_writes = 0
        for item in state.get("action_calls", []):
            stopped = await self._stop_if_requested()
            if stopped is not None:
                stopped["executed_observations"] = executed
                return stopped
            call = item["call"]
            approval_id = UUID(item["approval_id"])
            approval = await self.service._load_resume_approval(self.context, self.run, approval_id)
            if state.get("approval_batch_version") == 1:
                definition = state["tool_definitions"][call["name"]]
                args_hash = canonical_json_hash(call["arguments"])
                expected = compute_logical_action_id(
                    workspace_id=self.run.workspace_id,
                    run_id=self.run.id,
                    tool_revision_id=definition.revision_id,
                    canonical_args_hash=args_hash,
                    proposal_ordinal=state["model_round_count"] * 1000 + call["proposal_ordinal"],
                )
                if (
                    approval.decision_status != ApprovalDecisionStatus.APPROVED
                    or approval.logical_action_id != expected
                    or approval.tool_identity != definition.identity
                    or approval.tool_revision_id != definition.revision_id
                    or approval.canonical_args_hash != args_hash
                    or canonical_json_hash(approval.canonical_arguments) != args_hash
                ):
                    raise AgentHubError(
                        "APPROVAL_RESUME_MISMATCH", "The approved action has changed.", 409
                    )
            logical_action_ids.append(approval.logical_action_id)
            execution_span_started = time.perf_counter()
            execution_span = await _safe_start_span(
                self.service.trace_sink,
                "approval.execute",
                {
                    "workspace_id": self.context.workspace_id,
                    "run_id": str(self.run.id),
                    "approval_id": str(approval.id),
                    "logical_action_id": approval.logical_action_id,
                    "tool_identity": approval.tool_identity,
                    "decision_status": str(approval.decision_status),
                    "execution_status": str(approval.execution_status),
                },
            )
            span_status = "ok"
            span_failure_code: str | None = None
            span_execution_status = str(approval.execution_status)
            undispatched = False
            write_fence = None
            read_fence = None
            try:
                if approval.execution_status in {
                    ApprovalExecutionStatus.SUCCEEDED,
                    ApprovalExecutionStatus.FAILED,
                    ApprovalExecutionStatus.UNKNOWN_OUTCOME,
                }:
                    self._reconcile_support_state_success(approval)
                    result = restore_mcp_result(state, call, _approval_tool_result(approval))
                    executed[call["tool_call_id"]] = result
                    span_execution_status = str(approval.execution_status)
                    action_results.append(
                        {
                            "tool_call_id": call["tool_call_id"],
                            "logical_action_id": approval.logical_action_id,
                            "tool_identity": approval.tool_identity,
                            "status": (
                                approval.execution_status.value
                                if hasattr(approval.execution_status, "value")
                                else str(approval.execution_status)
                            ),
                            "error_code": approval.failure_code,
                        }
                    )
                    if approval.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME:
                        span_status = "error"
                        span_failure_code = approval.failure_code or "UNKNOWN_OUTCOME"
                        return {
                            "executed_observations": executed,
                            "run_status": "NEEDS_ATTENTION",
                            "failure_code": "ACTION_RECONCILIATION_REQUIRED",
                        }
                    continue
                definition = state["tool_definitions"][call["name"]]
                try:
                    current_context = await self.service._authoritative_run_context(
                        self.context, self.run
                    )
                except AgentHubError as error:
                    if error.status_code not in {403, 404}:
                        raise
                    span_status = "error"
                    span_failure_code = "RUN_ACTOR_ACCESS_REVOKED"
                    return {
                        "executed_observations": executed,
                        "run_status": "NEEDS_ATTENTION",
                        "failure_code": span_failure_code,
                    }
                self.context = current_context
                if not self._action_permissions_intact(definition, approval):
                    span_status = "error"
                    span_failure_code = "RUN_ACTOR_ACCESS_REVOKED"
                    return {
                        "executed_observations": executed,
                        "run_status": "NEEDS_ATTENTION",
                        "failure_code": span_failure_code,
                    }
                if (
                    approval.execution_status
                    not in {
                        ApprovalExecutionStatus.SUCCEEDED,
                        ApprovalExecutionStatus.FAILED,
                        ApprovalExecutionStatus.UNKNOWN_OUTCOME,
                    }
                    and "tool_run" not in self.context.permissions
                ):
                    span_status = "error"
                    span_failure_code = "RUN_ACTOR_ACCESS_REVOKED"
                    return {
                        "executed_observations": executed,
                        "run_status": "NEEDS_ATTENTION",
                        "failure_code": span_failure_code,
                    }
                with bind_action_claim(
                    self.run.id,
                    getattr(self, "execution_owner_token", None),
                    approval.logical_action_id,
                ):
                    claimed = await self.service.approval_service.claim_execution(
                        self.context, approval_id
                    )
                current = claimed
                if current is None:
                    current = await self.service.approval_service.get(self.context, approval_id)
                # Both the locked claim and a competing receipt are a second
                # read. Neither may replace the action validated by policy.
                approved_hash = getattr(approval, "canonical_args_hash", None)
                if approved_hash is not None and (
                    current.decision_status != ApprovalDecisionStatus.APPROVED
                    or current.logical_action_id != approval.logical_action_id
                    or current.idempotency_key != approval.logical_action_id
                    or current.tool_identity != approval.tool_identity
                    or current.tool_revision_id != approval.tool_revision_id
                    or current.canonical_args_hash != approved_hash
                    or canonical_json_hash(current.canonical_arguments) != approved_hash
                ):
                    span_status = "error"
                    span_failure_code = "APPROVAL_RESUME_MISMATCH"
                    return {
                        "executed_observations": executed,
                        "run_status": "NEEDS_ATTENTION",
                        "failure_code": span_failure_code,
                    }
                if claimed is None:
                    span_execution_status = str(current.execution_status)
                    if current.execution_status in {
                        ApprovalExecutionStatus.SUCCEEDED,
                        ApprovalExecutionStatus.FAILED,
                        ApprovalExecutionStatus.UNKNOWN_OUTCOME,
                    }:
                        self._reconcile_support_state_success(current)
                        executed[call["tool_call_id"]] = restore_mcp_result(
                            state, call, _approval_tool_result(current)
                        )
                        if current.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME:
                            span_status = "error"
                            span_failure_code = current.failure_code or "UNKNOWN_OUTCOME"
                            return {
                                "executed_observations": executed,
                                "run_status": "NEEDS_ATTENTION",
                                "failure_code": "ACTION_RECONCILIATION_REQUIRED",
                            }
                        continue
                    if current.execution_status == ApprovalExecutionStatus.NOT_STARTED:
                        stopped = await self._stop_if_requested()
                        if stopped is not None:
                            return {**stopped, "executed_observations": executed}
                    span_status = "error"
                    span_failure_code = "ACTION_CLAIM_LOST"
                    return {
                        "failure_code": span_failure_code,
                        "run_status": "NEEDS_ATTENTION",
                    }
                undispatched = True
                try:
                    self.context = await self.service._authoritative_run_context(
                        self.context, self.run
                    )
                except AgentHubError as error:
                    if error.status_code not in {403, 404}:
                        raise
                    revoked = True
                else:
                    revoked = not self._action_permissions_intact(definition, approval)
                if revoked:
                    span_status = "error"
                    span_failure_code = "RUN_ACTOR_ACCESS_REVOKED"
                    # Only the locked dispatch check may close this claim. A
                    # cancellation during that check must not bypass its guards.
                    undispatched = False
                    await self.service.approval_service.authorize_dispatch(
                        self.context,
                        claimed,
                        run_id=self.run.id,
                        owner=self.execution_owner_token,
                        consume=False,
                        access_revoked=True,
                    )
                    return {
                        "executed_observations": executed,
                        "run_status": "NEEDS_ATTENTION",
                        "failure_code": span_failure_code,
                    }
                if definition.effect is ToolEffect.WRITE:
                    guard = domain_policies(self.service).support.execution_guard(self)
                    if guard is not None:
                        decision = await guard.check(
                            context=self.context,
                            agent_run_id=self.run.id,
                            approval_id=approval_id,
                            definition=definition,
                            arguments=dict(claimed.canonical_arguments),
                        )
                        if not decision.allowed:
                            completed = await self._complete_claim(
                                approval_id,
                                approval.logical_action_id,
                                status=ApprovalExecutionStatus.FAILED,
                                failure_code=decision.failure_code,
                                safe_failure_message=decision.safe_message,
                            )
                            undispatched = False
                            span_execution_status = str(completed.execution_status)
                            executed[call["tool_call_id"]] = restore_mcp_result(
                                state, call, _approval_tool_result(completed)
                            )
                            if completed.execution_status == ApprovalExecutionStatus.SUCCEEDED:
                                self._reconcile_support_state_success(completed)
                            else:
                                span_status = "error"
                                span_failure_code = completed.failure_code or decision.failure_code
                                if completed.execution_status != ApprovalExecutionStatus.FAILED:
                                    return {
                                        "executed_observations": executed,
                                        "run_status": "NEEDS_ATTENTION",
                                        "failure_code": "ACTION_RECONCILIATION_REQUIRED",
                                    }
                            action_results.append(
                                {
                                    "tool_call_id": call["tool_call_id"],
                                    "logical_action_id": approval.logical_action_id,
                                    "tool_identity": approval.tool_identity,
                                    "status": span_execution_status,
                                    "error_code": completed.failure_code,
                                    "guard_decision": {
                                        "allowed": False,
                                        "failure_code": decision.failure_code,
                                        "cause": decision.cause,
                                    },
                                }
                            )
                            continue
                parent = current_dispatch_fence()
                if definition.effect is ToolEffect.WRITE:
                    write_fence = self._write_dispatch_fence(claimed, parent)
                    if not await write_fence.allowed():
                        return await self._dispatch_refused(executed)
                else:
                    read_fence = self._read_dispatch_fence(claimed, parent)
                undispatched = False
                self._active_approval_id = approval_id
                self._active_logical_action_id = approval.logical_action_id
                with (
                    bind_dispatch_fence(write_fence or read_fence),
                    mcp_call_scope(self, state, call) as attachments,
                ):
                    if definition.effect is ToolEffect.READ:
                        try:
                            read = await self._execute_published_read(
                                state,
                                {**call, "arguments": claimed.canonical_arguments},
                                approval_claim=(self.run.id, approval_id),
                            )
                        finally:
                            read_fence.stopped.set()
                        if read_fence.lost:
                            self._active_approval_id = None
                            return await self._dispatch_refused(executed)
                        result = (
                            ActionExecutionResult.succeeded(read.data)
                            if read.status is ToolResultStatus.SUCCESS
                            else ActionExecutionResult.failed(
                                read.error_code or "TOOL_EXECUTION_FAILED",
                                read.safe_message or "The read failed.",
                            )
                        )
                    else:
                        # The evaluation policy permit and the Run's write
                        # authority are independent. Both must allow dispatch.
                        try:
                            dispatch = partial(
                                self.service.action_runtime.execute,
                                self.context,
                                definition,
                                dict(claimed.canonical_arguments),
                                idempotency_key=claimed.idempotency_key,
                                evaluation_agent_run_id=(
                                    self.run.id
                                    if (
                                        getattr(self.run, "is_evaluation", False)
                                        or getattr(self.context, "execution_origin", "API")
                                        == "EVALUATION"
                                    )
                                    else None
                                ),
                            )
                            if (
                                definition.source_kind is ToolSourceKind.BUILTIN
                                and definition.identity == "cancel_ticket"
                            ):
                                support = domain_policies(self.service).support
                                result = await support.dispatch_cancellation(
                                    self, definition, claimed, dispatch
                                )
                            else:
                                result = await dispatch()
                        except Exception:
                            result = write_fence.interrupted()
                        finally:
                            # Inherited contexts cannot send after the executor returns.
                            write_fence.stopped.set()
                        if write_fence.refused:
                            self._active_approval_id = None
                            return await self._dispatch_refused(executed)
                        result = write_fence.classify(result)
                completed = await self._complete_claim(
                    approval_id,
                    approval.logical_action_id,
                    status=ApprovalExecutionStatus(result.status.value),
                    safe_result=(
                        {**result.data, MANIFEST_KEY: attachments}
                        if attachments and result.status is ActionExecutionStatus.SUCCEEDED
                        else result.data
                    ),
                    failure_code=result.failure_code,
                    safe_failure_message=result.safe_message,
                )
                self._active_approval_id = None
                if (
                    write_fence is not None
                    and write_fence.consumed
                    and result.status is ActionExecutionStatus.SUCCEEDED
                    and completed.execution_status == ApprovalExecutionStatus.SUCCEEDED
                    and getattr(completed, "decision_source", None) == "HUMAN"
                    and completed.decision_status == ApprovalDecisionStatus.APPROVED
                    and completed.execution_attempt_count == 1
                    and completed.dispatch_started_at is not None
                    and completed.executed_at is not None
                ):
                    consumed_writes += 1
                # An idempotent completion may return an earlier terminal receipt.
                self._reconcile_support_state_success(completed)
                span_execution_status = str(completed.execution_status)
                action_results.append(
                    {
                        "tool_call_id": call["tool_call_id"],
                        "logical_action_id": approval.logical_action_id,
                        "tool_identity": approval.tool_identity,
                        "status": span_execution_status,
                        "error_code": completed.failure_code,
                    }
                )
                executed[call["tool_call_id"]] = restore_mcp_result(
                    state, call, _approval_tool_result(completed)
                )
                if completed.execution_status != ApprovalExecutionStatus.SUCCEEDED:
                    span_status = "error"
                    span_failure_code = completed.failure_code or "ACTION_FAILED"
                    if completed.execution_status != ApprovalExecutionStatus.FAILED:
                        return {
                            "executed_observations": executed,
                            "run_status": "NEEDS_ATTENTION",
                            "failure_code": "ACTION_RECONCILIATION_REQUIRED",
                        }
            except asyncio.CancelledError:
                if (
                    (write_fence is not None and write_fence.refused)
                    or (read_fence is not None and read_fence.lost)
                ) and not asyncio.current_task().cancelling():
                    self._active_approval_id = None
                    return await self._dispatch_refused(executed)
                # A deadline may interrupt the second permission check or
                # domain guard after claim. No adapter has seen this action yet.
                if undispatched or (
                    write_fence is not None
                    and not write_fence.consumed
                    and not write_fence.consuming
                    and not write_fence.lost
                ):
                    self._active_approval_id = None
                    span_status = "error"
                    span_failure_code = span_failure_code or "ACTION_NOT_DISPATCHED"
                    await self._complete_claim(
                        approval_id,
                        approval.logical_action_id,
                        status=ApprovalExecutionStatus.FAILED,
                        failure_code=span_failure_code,
                        safe_failure_message="The action stopped before dispatch.",
                    )
                    span_execution_status = ApprovalExecutionStatus.FAILED.value
                raise
            finally:
                if write_fence is not None:
                    write_fence.stopped.set()
                    if write_fence.refused:
                        span_status = "error"
                        span_failure_code = "ACTION_DISPATCH_DENIED"
                await _safe_end_span(
                    execution_span,
                    {
                        "workspace_id": self.context.workspace_id,
                        "run_id": str(self.run.id),
                        "approval_id": str(approval.id),
                        "logical_action_id": approval.logical_action_id,
                        "tool_identity": approval.tool_identity,
                        "decision_status": str(approval.decision_status),
                        "execution_status": span_execution_status,
                        "latency_ms": round(
                            (time.perf_counter() - execution_span_started) * 1000, 3
                        ),
                        "failure_code": span_failure_code,
                    },
                    status=span_status,
                    failure_code=span_failure_code,
                )
        await self.step(
            "ACTION",
            "FAILED" if any(item["status"] == "FAILED" for item in action_results) else "SUCCEEDED",
            {
                "tool_count": len(executed),
                "tool_identities": [item["call"]["name"] for item in state.get("action_calls", [])],
                "logical_action_ids": logical_action_ids,
                "action_results": action_results,
            },
        )
        if consumed_writes and consumed_writes == len(state["action_calls"]):
            await self._refresh_receipt_actor(state)
        staged = await self._stage_results(state, state.get("proposed_tool_calls", []), executed)
        return {"executed_observations": executed, "action_calls": [], **staged}

    async def _refresh_receipt_actor(self, state: AgentRunState) -> None:
        """Narrow the actor only for a batch of newly consumed, confirmed writes.

        Dispatch checked the live operational grants under lock. Prior reads and
        frozen context retain the original permission baseline even if admission
        trimmed their messages. Subsequent dispatches still call verify_actor.
        """
        actor, run = self.context, self.run
        if (
            actor.execution_origin != "API"
            or not actor.permissions.intersection(_RECEIPT_ADMIN_GRANTS)
            or run.is_evaluation is not False
            or run.effective_thread_history_snapshot is not None
            or run.effective_memory_snapshot
            or run.effective_knowledge_snapshots
            or run.effective_wiki_publications
            or run.physical_read_count
            or getattr(getattr(self, "_read_budget", None), "used", 0)
            or getattr(self.service, "support_state_provider", None) is not None
            or state.get("history_message_count") != 0
            or state.get("memory_message_count") != 0
            or any(state.get(key) for key in _PROTECTED_RECEIPT_CONTEXT)
            # Legacy checkpoints may retain a tool result without read counters.
            or any(message.role == "tool" for message in state.get("messages", ()))
        ):
            return
        current = await self.service._authoritative_run_context(actor, run)
        if (
            current.user_id == actor.user_id == str(run.created_by)
            and current.workspace_id == actor.workspace_id == str(run.workspace_id)
            and current.organization.organization_id == actor.organization.organization_id
            and current.execution_origin == actor.execution_origin
            and current.permissions < actor.permissions
            and actor.permissions - current.permissions <= _RECEIPT_ADMIN_GRANTS
            and {"agent_run", "workspace_read", "tool_run", RUN_ACTION} <= current.permissions
        ):
            self.context = current

    async def _complete_claim(
        self, approval_id: UUID, logical_id: str | None, **outcome: Any
    ) -> Approval:
        if logical_id is None:
            # Detached deadline recovery can only flag uncertainty.
            if outcome["status"] is not ApprovalExecutionStatus.UNKNOWN_OUTCOME:
                raise AgentHubError("ACTION_OWNER_MISMATCH", "Missing action identity.", 409)
            return await self.service.approval_service.complete_execution(
                self.context, approval_id, **outcome
            )
        with bind_action_claim(self.run.id, self.execution_owner_token, logical_id):
            return await self.service.approval_service.complete_execution(
                self.context, approval_id, **outcome
            )

    def _read_dispatch_fence(
        self, claim: Approval, parent: DispatchFence | None
    ) -> ClaimedReadFence:
        run, owner, context = self.run, self.execution_owner_token, self.context

        async def active() -> bool:
            if parent is not None and not await parent.allowed():
                return False
            return await self.service.approval_service.authorize_dispatch(
                context, claim, run_id=run.id, owner=owner, consume=False
            )

        return ClaimedReadFence(
            active=active,
            stopped=asyncio.Event(),
            deadline=None,
            parent=parent,
            claim=(run.id, claim.id),
            restore_context=lambda db, actor: self.service._restore_origin(db, actor, run),
        )

    def _write_dispatch_fence(
        self, claim: Approval, parent: DispatchFence | None
    ) -> WriteDispatchFence:
        async def authorize(consume: bool) -> bool:
            if parent is not None and not await parent.allowed():
                return False
            return await self.service.approval_service.authorize_dispatch(
                self.context,
                claim,
                run_id=self.run.id,
                owner=self.execution_owner_token,
                consume=consume,
            )

        return WriteDispatchFence(
            active=lambda: authorize(False),
            stopped=asyncio.Event(),
            deadline=None,
            consume=lambda: authorize(True),
            parent=parent,
        )

    async def _dispatch_refused(self, executed):
        stopped = await self._stop_if_requested()
        return {
            "executed_observations": executed,
            **(stopped or {"run_status": "NEEDS_ATTENTION", "failure_code": "ACTION_CLAIM_LOST"}),
        }

    def _reconcile_support_state_success(self, approval: Approval) -> None:
        domain_policies(self.service).support.reconcile(self, approval)

    def _action_permissions_intact(self, definition: ToolDefinition, approval: Approval) -> bool:
        """Recheck the run actor immediately before a claimed action executes."""

        required = {"agent_run", "workspace_read", "tool_run"}
        if getattr(approval, "decision_source", None) == "DELEGATED":
            required.add("approve_action")
            if definition.effect.value == "WRITE":
                required.add("run_action")
        if (
            definition.source_kind is ToolSourceKind.BUILTIN
            and definition.identity in RAG_EVIDENCE_TOOL_IDENTITIES
        ):
            required.add("knowledge_run")
        return required.issubset(self.context.permissions)

    async def _execute_research_subagents(
        self, state: AgentRunState, arguments: Mapping[str, Any]
    ) -> ToolResult:
        return await execute_research_subagents(self, state, arguments)

    async def finish(self, state: AgentRunState) -> dict[str, Any]:
        failure_code = state.get("failure_code")
        status = state.get("run_status") or ("FAILED" if failure_code else "SUCCEEDED")
        # FINISH and the Run terminal row must commit together. The service
        # adds this pending record inside its Run-lock transaction.
        self.pending_finish = {
            "status": status,
            "safe_metadata": _safe_step_metadata(
                {
                    "status": status,
                    "error_code": failure_code,
                    "model_round": state.get("model_round_count", 0),
                    "tool_count": state.get("tool_call_count", 0),
                }
            ),
        }
        return {}

    async def _stop_if_requested(self) -> dict[str, Any] | None:
        async with self.service.session_factory() as session:
            status = await session.scalar(
                select(AgentRun.status).where(
                    AgentRun.workspace_id == UUID(self.context.workspace_id),
                    AgentRun.id == self.run.id,
                )
            )
        if status in {"CANCEL_REQUESTED", "CANCELLED"}:
            if status == "CANCEL_REQUESTED" and self.mode == "stream":
                if not self._cancel_requested_emitted:
                    self._cancel_requested_emitted = True
                    try:
                        await self._emit(
                            AgentEventType.RUN_CANCEL_REQUESTED,
                            {"status": "CANCEL_REQUESTED"},
                        )
                    except Exception:
                        logger.warning("agent_cancel_event_failed", exc_info=True)
            return {"run_status": "CANCELLED"}
        if status == "NEEDS_ATTENTION":
            return {
                "run_status": "NEEDS_ATTENTION",
                "failure_code": "ACTION_RECONCILIATION_REQUIRED",
            }
        return None

    def after_prepare(self, state: AgentRunState) -> str:
        return "finish" if state.get("failure_code") else "summary"

    def after_summary(self, state: AgentRunState) -> str:
        return "finish" if state.get("failure_code") else "model"

    def after_model(self, state: AgentRunState) -> str:
        if state.get("paper_sentence_selection_pending") and not (
            state.get("failure_code") or state.get("run_status")
        ):
            return "model"
        return (
            "finish"
            if state.get("failure_code") or state.get("final_output") is not None
            else "tool_proposal"
        )

    def after_proposal(self, state: AgentRunState) -> str:
        return "finish" if state.get("failure_code") else "policy"

    def after_policy(self, state: AgentRunState) -> str:
        if state.get("failure_code") or state.get("run_status"):
            return "finish"
        if state.get("action_calls"):
            return "action_execute"
        return "read_execute"

    def after_actions(self, state: AgentRunState) -> str:
        # A reconciler can already have persisted the terminal step while
        # a former owner was suspended. Never append observations or call
        # another model after a refused or cancelled dispatch.
        if state.get("run_status"):
            return "finish"
        if state.get("pending_tool_calls") and not state.get("failure_code"):
            return "read_execute"
        return "observation"

    def after_observation(self, state: AgentRunState) -> str:
        return "finish" if state.get("failure_code") else "model"

    async def step(
        self,
        kind: str,
        status: str,
        metadata: Mapping[str, Any],
        *,
        dispatch_scope: str | None = None,
        coach_view: dict | None = None,
    ) -> None:
        self.sequence += 1
        await self.service._append_step(
            self.context,
            self.run.id,
            self.sequence,
            kind=kind,
            status=status,
            safe_metadata=_safe_step_metadata(metadata),
            dispatch_scope=dispatch_scope,
            **({"coach_view": coach_view} if coach_view is not None else {}),
        )
