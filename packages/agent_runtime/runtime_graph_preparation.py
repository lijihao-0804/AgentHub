"""Assemble the initial frozen tool catalog and context for a Run."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from packages.agent_runtime.analysis_table import analysis_turn_instruction
from packages.agent_runtime.context_budget import ContextBudgetConfig, ContextBudgetPolicy
from packages.agent_runtime.deferred_tools import partition_catalog
from packages.agent_runtime.frozen import frozen_summary_request_identity, parse_frozen_agent_spec
from packages.agent_runtime.history_checkpoint import (
    history_checkpoint_binding,
    summary_boundary_marker,
)
from packages.agent_runtime.history_runtime import plan_history_view
from packages.agent_runtime.kv_prefix import append_turn_reminders
from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    history_hint,
    thread_history_search_definition,
)
from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.runtime_domains import domain_policies
from packages.agent_runtime.runtime_projection import _RUNTIME_POLICY, AgentRunState, _is_uuid
from packages.agent_runtime.support_facts import support_system_prompt
from packages.agent_runtime.tool_offload import READ_ARTIFACT, read_tool_artifact_definition
from packages.agent_runtime.work_layer import PLAIN_TEXT_PREFIX_V1
from packages.agent_runtime.working_state import PLAN_TASK, initial_notes, working_state_definition
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage
from packages.tools.runtime import PublishedToolCatalog

logger = logging.getLogger(__name__)


class _RuntimeGraphPreparationMixin:
    async def prepare(self, state: AgentRunState) -> dict[str, Any]:
        try:
            workspace_id = UUID(self.context.workspace_id)
            async with self.service.session_factory() as session:
                version = await session.scalar(
                    select(AgentVersion).where(
                        AgentVersion.workspace_id == workspace_id,
                        AgentVersion.id == self.run.agent_version_id,
                    )
                )
                if version is None:
                    raise AgentHubError(
                        "AGENT_VERSION_NOT_FOUND", "The published agent version was not found.", 404
                    )
                if canonical_json_hash(version.resolved_spec) != version.resolved_spec_hash:
                    raise AgentHubError(
                        "AGENT_VERSION_INTEGRITY_ERROR",
                        "The published agent version is invalid.",
                        422,
                    )
                if (
                    self.run.resolved_spec_hash is not None
                    and self.run.resolved_spec_hash != version.resolved_spec_hash
                ):
                    raise AgentHubError(
                        "AGENT_VERSION_INTEGRITY_ERROR",
                        "The run does not match its published agent version.",
                        422,
                    )
                spec = parse_frozen_agent_spec(version.resolved_spec, workspace_id=workspace_id)
                if version.spec_schema_version != version.resolved_spec.get("spec_schema_version"):
                    raise AgentHubError(
                        "AGENT_VERSION_INTEGRITY_ERROR",
                        "The published agent version schema is inconsistent.",
                        422,
                    )
                summary_policy = spec.runtime.get("summary_policy")
                if isinstance(summary_policy, Mapping):
                    request_identity = frozen_summary_request_identity(summary_policy)
                    if request_identity["request_mode"] == "non_thinking":
                        self._require_local_summary_experiment(spec)
                definitions = await PublishedToolCatalog(session).list(
                    workspace_id=workspace_id, agent_version_id=version.id
                )
            tool_definitions = {definition.identity: definition for definition in definitions}
            summary_source_policy = (
                PLAIN_TEXT_PREFIX_V1
                if isinstance(spec.runtime.get("summary_policy"), Mapping)
                and spec.runtime["summary_policy"].get("enabled") is True
                else None
            )
            memory_messages, memory_metadata = await self._memories(
                spec, workspace_id=workspace_id, agent_id=version.agent_id
            )
            history_conversation = None
            legacy_ids: list[UUID] = []
            dependencies = {}
            if spec.runtime.get("history_policy") == "deterministic_history_v1":
                history_conversation = await self._frozen_thread_history(
                    workspace_id,
                    summary_source_policy=summary_source_policy,
                )
            if history_conversation is None:
                history, history_metadata = await self._thread_history(
                    workspace_id, source_ids=legacy_ids, dependencies=dependencies
                )
            else:
                manifest = history_conversation.source_manifest
                history, history_metadata = (
                    [],
                    {
                        "thread_id": str(self.run.thread_id),
                        "turns_available": history_conversation.turns_available,
                        "turns_included": len(history_conversation.turns),
                        "turns_dropped_by_window": max(
                            history_conversation.turns_available - len(history_conversation.turns),
                            0,
                        ),
                        "source_status": manifest.status if manifest is not None else "UNKNOWN",
                    },
                )
            runtime_policy = _RUNTIME_POLICY
            turn_reminders: list[str] = []
            # A legacy catalog binding owns its name, including the model hint.
            if (
                THREAD_HISTORY_SEARCH not in tool_definitions
                and self._thread_history_search_enabled(spec)
            ):
                tool_definitions[THREAD_HISTORY_SEARCH] = thread_history_search_definition()
                dropped = 0
                if history_metadata is not None:
                    dropped = int(history_metadata.get("turns_dropped_by_window", 0))
                # Keep messages[0] KV-cache-invariant across turns: put only the
                # static tool hint in the prefix, and move the changing dropped-turn
                # count to the tail user message reminder.
                runtime_policy = "\n\n".join(
                    (_RUNTIME_POLICY, history_hint(turns_dropped_by_window=0))
                )
                if dropped > 0:
                    turn_reminders.append(history_hint(turns_dropped_by_window=dropped))
            if (
                isinstance(spec.runtime.get("tool_output_offload"), Mapping)
                and spec.runtime["tool_output_offload"].get("enabled") is True
            ):
                tool_definitions[READ_ARTIFACT] = read_tool_artifact_definition(
                    identity=READ_ARTIFACT
                )
            scratchpad = {}
            if spec.runtime.get("working_state_enabled") is True:
                if not getattr(self, "_checkpoint_active", False):
                    raise AgentHubError(
                        "WORKING_STATE_CHECKPOINT_REQUIRED",
                        "Run-local working notes require synchronous checkpoints.",
                        422,
                    )
                if PLAN_TASK in tool_definitions:
                    raise AgentHubError("DUPLICATE_TOOL_IDENTITY", "Planning name conflict.", 422)
                tool_definitions[PLAN_TASK] = working_state_definition()
                scratchpad = {"working_state": initial_notes(self.run.input_text)}
            domain_policies(self.service).research.register(spec, tool_definitions)
            tool_definitions, deferred = partition_catalog(tool_definitions, spec.runtime)
            if deferred:
                # Keep the original partition threshold, then expose only
                # roles backed by the resulting visible catalog.
                domain_policies(self.service).research.register(spec, tool_definitions)
                scratchpad["deferred_tools"] = deferred
            ordered_tool_definitions = tuple(
                sorted(tool_definitions.values(), key=lambda definition: definition.identity)
            )
            system_prompt = support_system_prompt(
                spec.system_prompt, spec.runtime, ordered_tool_definitions
            )
            analysis_rule = analysis_turn_instruction(spec.runtime, self.run.input_text)
            if analysis_rule is not None:
                turn_reminders.append(analysis_rule)
            user_task_content = append_turn_reminders(self.run.input_text, turn_reminders)
            history_plan_metadata = None
            history_checkpoint_binding_value = None
            history_exchange_ids = None
            historical_registry = None
            if history_conversation is not None:
                historical_registry = await self._history_evidence_registry(
                    history_conversation, workspace_id=workspace_id
                )
                source_memory_messages = list(memory_messages)
                budget = ContextBudgetConfig.from_runtime(spec.runtime)
                policy = ContextBudgetPolicy(spec, budget)
                permission_snapshot = f"user:{self.context.user_id};permissions:" + ",".join(
                    sorted(self.context.permissions)
                )
                planned = plan_history_view(
                    policy=policy,
                    conversation=history_conversation,
                    mandatory_messages=(
                        ModelMessage(role="system", content=runtime_policy),
                        ModelMessage(role="system", content=system_prompt),
                        ModelMessage(role="user", content=user_task_content),
                    ),
                    memory_messages=memory_messages,
                    tools=self._model_tool_definitions(tool_definitions),
                    permission_snapshot=permission_snapshot,
                    return_blocked_plan=bool(spec.runtime.get("summary_policy", {}).get("enabled")),
                    summary_source_policy=summary_source_policy,
                )
                history = list(planned.messages)
                history_exchange_ids = list(planned.exchange_ids)
                memory_messages = list(planned.memory_messages)
                plan = planned.plan
                frozen_plan = {
                    "version": plan.plan_version,
                    "counter_id": plan.counter_id,
                    "counter_version": plan.counter_version,
                    "permission_snapshot": permission_snapshot,
                    "pre_trim_tokens": plan.pre_trim_tokens,
                    "planned_tokens": plan.planned_tokens,
                    "retained_tokens": plan.retained_tokens,
                    "retained_group_ids": list(plan.retained_group_ids),
                    "dropped_group_ids": list(plan.dropped_group_ids),
                    "reasons": [reason.value for reason in plan.reasons],
                    "insufficiencies": [item.code.value for item in plan.insufficiencies],
                    "decisions": [
                        {
                            "group_id": item.group_id,
                            "category": item.category.value,
                            "eligibility": item.summary_eligibility.value,
                            "eligibility_reason": item.summary_eligibility_reason,
                            "tokens": item.tokens,
                            "retained": item.retained,
                            "reason": item.reason.value,
                        }
                        for item in plan.decisions
                    ],
                }
                await self._install_thread_history_plan(frozen_plan, workspace_id=workspace_id)
                history_checkpoint_binding_value = history_checkpoint_binding(
                    workspace_id=workspace_id,
                    thread_id=self.run.thread_id,
                    run_id=self.run.id,
                    agent_version_id=self.run.agent_version_id,
                    resolved_spec_hash=version.resolved_spec_hash,
                    snapshot=self.run.effective_thread_history_snapshot,
                )
                boundary = (
                    summary_boundary_marker(state.get("model_round_count", 0))
                    if spec.runtime.get("summary_policy", {}).get("enabled")
                    else None
                )
                history_plan_blocked = not plan.ready_for_dispatch
                if not plan.ready_for_dispatch:
                    if boundary is None or history_conversation is None:
                        await self.step(
                            "PREPARE",
                            "FAILED",
                            {"error_code": "AGENT_HISTORY_CONTEXT_INSUFFICIENT"},
                        )
                        return {
                            "failure_code": "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                            "runtime": spec.runtime,
                            "history_checkpoint_binding": history_checkpoint_binding_value,
                            **({"summary_boundary": boundary} if boundary is not None else {}),
                        }
                    # The blocked planner view has no sendable history. The
                    # summary node must re-read the fixed sources, re-prove
                    # eligibility and replace only an exactly covered prefix.
                    history = []
                    history_exchange_ids = []
                    memory_messages = source_memory_messages
                history_plan_metadata = {
                    "version": plan.plan_version,
                    "pre_trim_tokens": plan.pre_trim_tokens,
                    "planned_tokens": plan.planned_tokens,
                    "retained_tokens": plan.retained_tokens,
                    "pre_trim_pressure": plan.pre_trim_pressure.value,
                    "group_count": plan.input_group_count,
                    "reasons": [reason.value for reason in plan.reasons],
                }
            # Keep invariant system messages and append-only history at the
            # prefix, and place per-turn dynamic memory immediately before the
            # current user task so changing recalled memories does not
            # invalidate provider KV-cache across the conversation history.
            messages = [
                ModelMessage(role="system", content=runtime_policy),
                ModelMessage(role="system", content=system_prompt),
                *history,
                *memory_messages,
                ModelMessage(role="user", content=user_task_content),
            ]
            step_metadata: dict[str, Any] = {
                "tool_count": len(tool_definitions),
                "step_count": self.sequence + 1,
            }
            if history_metadata is not None:
                step_metadata["thread_context"] = history_metadata
            if history_plan_metadata is not None:
                step_metadata.update(
                    {f"history_plan_{key}": value for key, value in history_plan_metadata.items()}
                )
            if memory_metadata is not None:
                step_metadata["memory"] = memory_metadata
            await self.step("PREPARE", "SUCCEEDED", step_metadata)
            return {
                "messages": messages,
                "spec": spec,
                "runtime": spec.runtime,
                "tool_definitions": tool_definitions,
                **scratchpad,
                "memory_message_count": len(memory_messages),
                **(
                    {
                        "planned_memory_hash": canonical_json_hash(
                            [message.content for message in source_memory_messages]
                        )
                    }
                    if history_conversation is not None and memory_messages
                    else {}
                ),
                "memory_ids": tuple(
                    UUID(value)
                    for value in (
                        (getattr(self.run, "effective_memory_snapshot", {}) or {}).get(
                            "memory_ids", []
                        )
                    )
                    if _is_uuid(value)
                ),
                "history_message_count": len(history),
                **({"legacy_history_run_ids": legacy_ids} if legacy_ids else {}),
                **({"turn_evidence_registry": dependencies} if dependencies else {}),
                **(
                    {"history_exchange_ids": history_exchange_ids}
                    if history_exchange_ids is not None
                    else {}
                ),
                **(
                    {"summary_plan_blocked": history_plan_blocked}
                    if history_conversation is not None and summary_source_policy is not None
                    else {}
                ),
                **(
                    {"history_checkpoint_binding": history_checkpoint_binding_value}
                    if history_checkpoint_binding_value is not None
                    else {}
                ),
                **(
                    {"summary_boundary": boundary}
                    if history_conversation is not None and boundary is not None
                    else {}
                ),
                **(
                    {"rag_evidence_registry": historical_registry, "rag_evidence_sequence": 0}
                    if historical_registry is not None
                    else {}
                ),
                **(
                    {"turn_transcript": [ModelMessage(role="user", content=self.run.input_text)]}
                    if history_conversation is not None
                    else {}
                ),
            }
        except AgentHubError as error:
            await self.step("PREPARE", "FAILED", {"error_code": error.code})
            return {"failure_code": error.code}
        except SQLAlchemyError:
            logger.warning("agent_prepare_database_failed", exc_info=True)
            await self.step("PREPARE", "FAILED", {"error_code": "AGENT_PREPARE_DATABASE_FAILURE"})
            return {"failure_code": "AGENT_PREPARE_DATABASE_FAILURE"}
        except Exception:
            logger.warning("agent_prepare_failed", exc_info=True)
            await self.step("PREPARE", "FAILED", {"error_code": "AGENT_PREPARE_FAILED"})
            return {"failure_code": "AGENT_PREPARE_FAILED"}
