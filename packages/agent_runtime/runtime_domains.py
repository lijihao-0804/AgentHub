"""Registered runtime policies for research delegation and support action checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from packages.agent_runtime.research_subagents import (
    DELEGATE_RESEARCH_SUBTASKS,
    build_research_subagent_templates,
    delegate_research_subtasks_definition,
)
from packages.agent_runtime.runtime_projection import _SYSTEM_PREFIX_LENGTH, AgentRunState
from packages.approvals import ApprovalExecutionStatus
from packages.approvals.models import Approval
from packages.knowledge.contextual_rewrite import contextual_query
from packages.knowledge.contracts import QUERY_REWRITES
from packages.knowledge.paper_comparison import paper_comparison_query
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolResultStatus,
    ToolRisk,
    ToolSourceKind,
)

_DELEGATE = delegate_research_subtasks_definition()


def is_research_delegate(definition: object) -> bool:
    return (
        isinstance(definition, ToolDefinition)
        and definition.identity == _DELEGATE.identity
        and definition.source_kind is ToolSourceKind.BUILTIN
        and definition.effect is ToolEffect.READ
        and definition.revision_id == _DELEGATE.revision_id
        and definition.spec_hash == _DELEGATE.spec_hash
    )


def _searched_knowledge_this_turn(state: AgentRunState) -> bool:
    for message in reversed(state.get("turn_transcript", state.get("messages", ()))):
        if message.role == "user":
            break
        if message.role == "tool" and message.name == "search_knowledge":
            return True
    return False


class ResearchPolicy:
    @staticmethod
    def register(spec, tool_definitions):
        from packages.core.research_batch import delegation_configured

        if not delegation_configured(spec.runtime):
            return
        existing = tool_definitions.get(DELEGATE_RESEARCH_SUBTASKS)
        if existing is not None and not is_research_delegate(existing):
            return
        custom = spec.runtime.get("subagents")
        if custom:
            tool_definitions[DELEGATE_RESEARCH_SUBTASKS] = delegate_research_subtasks_definition(
                custom["templates"]
            )
            return
        subagent_cfg = spec.runtime.get("research_subagents")
        subagent_explicit = (
            subagent_cfg.get("enabled") if isinstance(subagent_cfg, Mapping) else None
        )
        # Refresh after each catalog rotation, including when the last
        # eligible read disappeared. Use the worker's exact permission filter.
        roles = [t.template_id for t in build_research_subagent_templates(tool_definitions)]
        if not roles:
            tool_definitions.pop(DELEGATE_RESEARCH_SUBTASKS, None)
            return
        tool_definitions[DELEGATE_RESEARCH_SUBTASKS] = delegate_research_subtasks_definition(
            default_roles=roles, require_parallel=subagent_explicit is True
        )

    @staticmethod
    def rewrite(state, run, name, normalized_arguments, calls):
        if name == "search_knowledge" and isinstance(normalized_arguments.get("query"), str):
            definition = state.get("tool_definitions", {}).get(name)
            if (
                definition is not None
                and definition.source_kind is ToolSourceKind.BUILTIN
                and definition.retrieval_config.get("query_rewrite") in QUERY_REWRITES
                and normalized_arguments["query"].strip()
                and len(normalized_arguments["query"]) <= 4000
                and not any(previous["name"] == name for previous in calls)
                and not _searched_knowledge_this_turn(state)
            ):
                strategy = definition.retrieval_config["query_rewrite"]
                if strategy == "contextual_rewrite_v1":
                    count = state.get("history_message_count", 0)
                    messages = state.get("messages", ())
                    end = _SYSTEM_PREFIX_LENGTH + count
                    if count <= 0 or end >= len(messages):
                        return None
                    rewritten = contextual_query(
                        run.input_text,
                        normalized_arguments["query"],
                        [
                            m.content
                            for m in messages[_SYSTEM_PREFIX_LENGTH:end]
                            if m.role == "user"
                        ],
                    )
                else:
                    rewritten = paper_comparison_query(
                        run.input_text,
                        proposed_query=normalized_arguments["query"]
                        if strategy == "paper_comparison_v2"
                        else None,
                    )
                if rewritten is not None:
                    normalized_arguments["query"] = rewritten
                    rewrite_meta = {
                        "field": "query",
                        "strategy": definition.retrieval_config["query_rewrite"],
                    }
                else:
                    rewrite_meta = None
            else:
                rewrite_meta = None
        else:
            rewrite_meta = None
        return rewrite_meta


class SupportPolicy:
    @staticmethod
    async def dispatch_cancellation(graph, definition, claimed, dispatch):
        """Re-verify the server intent after approval, only for this dispatch."""
        from sqlalchemy import select

        from packages.support.ticket_cancellation import (
            CancellationCallPermit,
            reset_cancellation_permit,
            resolve_intent,
            set_cancellation_permit,
        )
        from packages.threads.models import AgentThread
        from packages.tools.actions import ActionExecutionResult

        refusal = ActionExecutionResult.failed(
            "CANCEL_INTENT_NOT_VERIFIED", "Ticket cancellation is unavailable."
        )
        run = graph.run
        provider = graph.service.cancelled_intent_provider
        if (
            provider is None
            or run.thread_id is None
            or definition.effect is not ToolEffect.WRITE
            or definition.risk_level is not ToolRisk.HIGH
            or definition.approval_policy is not ToolApprovalPolicy.ALWAYS
            or claimed.decision_source != "HUMAN"
            or claimed.decided_by is None
            or claimed.requested_by != run.created_by
            or str(run.created_by) != graph.context.user_id
        ):
            return refusal
        async with graph.service.session_factory() as session:
            thread = await session.scalar(
                select(AgentThread).where(
                    AgentThread.workspace_id == run.workspace_id,
                    AgentThread.id == run.thread_id,
                    AgentThread.created_by == run.created_by,
                )
            )
        if thread is None:
            return refusal
        try:
            intent = await resolve_intent(
                provider,
                context=graph.context,
                run=run,
                thread=thread,
                case_id=graph.service.reply_scope_case_id,
            )
        except Exception:
            intent = None
        if intent is None or intent.ticket_ref != claimed.canonical_arguments.get("ticket_ref"):
            return refusal
        token = set_cancellation_permit(
            CancellationCallPermit(intent, str(run.id), intent.case_id, claimed.canonical_args_hash)
        )
        try:
            return await dispatch()
        finally:
            reset_cancellation_permit(token)

    @staticmethod
    def before_approval(graph, definition, arguments):
        provider = getattr(graph.service, "support_write_guard_provider", None)
        guard = provider(graph.run) if provider is not None else None
        if guard is not None and definition.effect is ToolEffect.WRITE:
            check = guard.check(
                context=graph.context,
                agent_run_id=graph.run.id,
                definition=definition,
                arguments=arguments,
            )
            if not check.allowed:
                return ToolResult.failure(
                    check.failure_code or "SUPPORT_WRITE_BLOCKED",
                    check.safe_message or "The write requires confirmation.",
                )
        return None

    @staticmethod
    async def before_approval_async(graph, definition, arguments):
        refusal = SupportPolicy.before_approval(graph, definition, arguments)
        if refusal is not None:
            return refusal
        if (
            definition.source_kind is ToolSourceKind.BUILTIN
            and definition.identity == "refund_order"
        ):
            from packages.support.refund_service import RefundOrderService

            refund_svc = RefundOrderService(graph.service.session_factory)
            return await refund_svc.validate_before_approval(
                context=graph.context,
                input_text=str(getattr(graph.run, "input_text", "") or ""),
                arguments=arguments,
            )
        if definition.source_kind is ToolSourceKind.BUILTIN and definition.identity in {
            "create_ticket",
            "cancel_ticket",
        }:
            provider = getattr(graph.service, "cancelled_intent_provider", None)
            if definition.identity == "cancel_ticket" and provider is None:
                return ToolResult.failure(
                    "CANCEL_INTENT_NOT_VERIFIED", "Ticket cancellation is unavailable."
                )
            if provider is not None:
                try:
                    from uuid import UUID

                    from sqlalchemy import select

                    from packages.support.ticket_cancellation import (
                        VerifiedCancelledIntent,
                        resolve_create_authorization,
                    )
                    from packages.threads.models import AgentThread

                    thread = None
                    if getattr(graph.run, "thread_id", None) is not None:
                        ws_id = UUID(str(graph.context.workspace_id))
                        async with graph.service.session_factory() as session:
                            thread = await session.scalar(
                                select(AgentThread).where(
                                    AgentThread.workspace_id == ws_id,
                                    AgentThread.id == graph.run.thread_id,
                                )
                            )
                    authorization = await resolve_create_authorization(
                        provider,
                        context=graph.context,
                        run=graph.run,
                        thread=thread,
                        case_id=getattr(graph.service, "reply_scope_case_id", None),
                        arguments=arguments,
                    )
                    if definition.identity == "cancel_ticket":
                        registry = getattr(graph.service.action_runtime, "registry", None)
                        if (
                            not isinstance(authorization, VerifiedCancelledIntent)
                            or arguments.get("ticket_ref") != authorization.ticket_ref
                            or registry is None
                            or registry.resolve("cancel_ticket") is None
                        ):
                            return ToolResult.failure(
                                "CANCEL_INTENT_NOT_VERIFIED",
                                "Ticket cancellation is unavailable.",
                            )
                    elif isinstance(authorization, VerifiedCancelledIntent):
                        return ToolResult.failure(
                            "CANCELLED_INTENT_REUSE_REQUIRED",
                            "A cancelled request cannot be recreated in this turn.",
                        )
                except Exception:
                    return ToolResult.failure(
                        "CANCEL_INTENT_NOT_VERIFIED",
                        "The ticket intent could not be verified.",
                    )
        return None

    @staticmethod
    def execution_guard(graph):
        guard_provider = getattr(graph.service, "order_ownership_guard_provider", None)
        guard = guard_provider(graph.run) if guard_provider is not None else None
        return guard

    @staticmethod
    def observe_reads(graph, calls, pairs):
        support_state_provider = getattr(graph.service, "support_state_provider", None)
        if support_state_provider is not None:
            support_state = support_state_provider(graph.run)
            if support_state is not None:
                for call, (_, result) in zip(calls, pairs, strict=True):
                    if (
                        result.status is ToolResultStatus.SUCCESS
                        and isinstance(result.data, Mapping)
                        and support_state.observes_tool_result(call["name"])
                    ):
                        support_state.observe_tool_result(
                            run_id=graph.run.id,
                            tool_identity=call["name"],
                            arguments=dict(call.get("arguments") or {}),
                            status=result.status.value,
                            data=result.data,
                        )

    @staticmethod
    def reconcile(graph, approval: Approval) -> None:
        """Close the crash window between an approved write and state persistence."""

        if approval.execution_status != ApprovalExecutionStatus.SUCCEEDED:
            return
        safe_result = approval.safe_result
        if not isinstance(safe_result, Mapping):
            return
        support_state_provider = getattr(graph.service, "support_state_provider", None)
        if support_state_provider is None:
            return
        support_state = support_state_provider(graph.run)
        if support_state is not None:
            support_state.observe_action_result(
                run_id=graph.run.id,
                tool_identity=approval.tool_identity,
                arguments=dict(approval.canonical_arguments),
                status="SUCCEEDED",
                data=safe_result,
            )


@dataclass(frozen=True)
class RuntimeDomainPolicies:
    support: SupportPolicy = SupportPolicy()
    research: ResearchPolicy = ResearchPolicy()


_DEFAULT_POLICIES = RuntimeDomainPolicies()


def domain_policies(service) -> RuntimeDomainPolicies:
    return getattr(service, "domain_policies", _DEFAULT_POLICIES)
