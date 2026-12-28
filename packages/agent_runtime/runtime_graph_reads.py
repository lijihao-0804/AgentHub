"""Ordered execution of policy-approved read tools and run-local artifact storage."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from functools import partial
from typing import Any
from uuid import UUID

from packages.agent_runtime.context.default_history import inherit_sources, record_read
from packages.agent_runtime.context.history_authorization import record_history_result
from packages.agent_runtime.context_budget import ContextBudgetConfig
from packages.agent_runtime.deferred_tools import is_tool_search, search_catalog
from packages.agent_runtime.events import AgentEventType
from packages.agent_runtime.evidence_registry import RAG_EVIDENCE_TOOL_IDENTITIES
from packages.agent_runtime.graph.dispatch_guard import cancellable_dispatch, verify_actor
from packages.agent_runtime.mcp_hooks import mcp_call_scope
from packages.agent_runtime.memory_tools import THREAD_HISTORY_SEARCH, is_thread_history_search
from packages.agent_runtime.read_budget import read_budget
from packages.agent_runtime.research_subagents import DELEGATE_RESEARCH_SUBTASKS
from packages.agent_runtime.runtime_domains import domain_policies, is_research_delegate
from packages.agent_runtime.runtime_projection import (
    _BINDING_FAILURES,
    AgentRunState,
    _bounded_tool_result,
    _checkpoint_tool_result,
)
from packages.agent_runtime.tool_artifacts import READERS, RunToolArtifacts
from packages.agent_runtime.tool_offload import read_tool_artifact_definition
from packages.agent_runtime.work_layer import RecordedToolCall
from packages.agent_runtime.working_state import is_planner, propose
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.knowledge.contracts import (
    AUXILIARY_SELECTORS,
    LOCAL_EVIDENCE_SELECTORS,
    PRODUCT_MODEL_SELECTORS,
)
from packages.model_gateway.gateway import SessionScopedModelGenerator
from packages.tools.contracts import ToolDefinition, ToolResult, ToolResultStatus, ToolSourceKind

logger = logging.getLogger(__name__)


class _RuntimeGraphReadsMixin:
    async def _execute_published_read(self, state, call, *, approval_claim=None):
        selection = {}
        definition = state.get("tool_definitions", {}).get(call["name"])
        if (
            call["name"] == "search_knowledge"
            and definition is not None
            and definition.retrieval_config.get("evidence_set_selector") in PRODUCT_MODEL_SELECTORS
            and definition.source_kind is ToolSourceKind.BUILTIN
        ):
            spec = state["spec"]
            binding = (
                SessionScopedModelGenerator(
                    self.service.session_factory, self.service.model_gateway_factory
                ),
                spec.model_plan,
            )
            policy = getattr(spec, "runtime", {}).get("context_policy")
            # The primary profile carries frozen deployment/provider metadata.
            # Forward independent constraints, never the main call's net allowance.
            if policy is not None:
                constraints = {
                    key: policy[key]
                    for key in (
                        "preset",
                        "workspace_input_limit",
                        "workspace_input_limit_source",
                        "safety_reserve_tokens",
                        "safety_reserve_percent",
                    )
                    if key in policy
                }
                selection["selector_binding"] = (*binding, constraints)
            else:
                selection["selector_binding"] = binding
        if (
            call["name"] == "search_knowledge"
            and definition is not None
            and definition.source_kind is ToolSourceKind.BUILTIN
            and definition.retrieval_config.get("cross_turn_dedup") is True
        ):
            seen_ids = frozenset(
                str(cid)
                for entry in state.get("rag_evidence_registry", {}).values()
                if isinstance(entry, Mapping)
                for cid in (
                    (entry.get("reference") or {}).get("chunk_id")
                    if isinstance(entry.get("reference"), Mapping)
                    else None,
                )
                if isinstance(cid, str) and cid
            )
            if seen_ids:
                selection["seen_chunk_ids"] = seen_ids
        if approval_claim is not None:
            selection["approval_claim"] = approval_claim
        execute = partial(
            self.service.tool_runtime.execute,
            context=self.context,
            agent_version_id=self.run.agent_version_id,
            tool_identity=call["name"],
            arguments=call["arguments"],
            tool_call_id=call["tool_call_id"],
            effective_snapshot_refs=tuple(state.get("effective_knowledge_snapshots", [])),
            effective_wiki_publications=tuple(state.get("effective_wiki_publications", [])),
            evaluation_agent_run_id=(
                self.run.id
                if (
                    getattr(self.run, "is_evaluation", False)
                    or getattr(self.context, "execution_origin", "API") == "EVALUATION"
                )
                else None
            ),
            **selection,
        )
        if approval_claim is None:
            # Automatic reads and Workers already acquired their shared slot.
            async with cancellable_dispatch(self):
                return await execute()
        async with read_budget(self, state).admit(self, state) as refusal:
            if refusal is not None:
                return refusal
            async with cancellable_dispatch(self, claimed_read=True):
                return await execute()

    @staticmethod
    def _is_artifact_reader(state: AgentRunState, name: str) -> bool:
        if name not in READERS:
            return False
        definition = state.get("tool_definitions", {}).get(name)
        return (
            isinstance(definition, ToolDefinition)
            and definition.source_kind is ToolSourceKind.BUILTIN
            and definition.identity == name
            and definition.revision_id == read_tool_artifact_definition(identity=name).revision_id
        )

    def _tool_artifacts(self) -> RunToolArtifacts:
        return RunToolArtifacts(
            self.service.tool_artifact_store, UUID(str(self.context.workspace_id)), self.run.id
        )

    async def _stage_observation(self, state, name, result, manifests):
        # An empty search has no source ID to prove an opaque preview. Keep
        # zero hits explicit, omitting the echoed query only when it won't fit.
        if (
            name == THREAD_HISTORY_SEARCH
            and is_thread_history_search(state.get("tool_definitions", {}).get(name))
            and result.status is ToolResultStatus.SUCCESS
            and isinstance(result.data, Mapping)
            and result.data.get("turns") == []
        ):
            cap = ContextBudgetConfig(**state["runtime"]["context_budget"]).max_tool_result_tokens
            payload = _bounded_tool_result(result, max_tool_result_tokens=cap)
            if payload.get("truncated"):
                payload["data"] = {"match_count": 0, "turns": []}
                del payload["truncated"]
            return payload
        config = state.get("runtime", {}).get("tool_output_offload")
        if not isinstance(config, Mapping) or config.get("enabled") is not True:
            return None
        if (
            name == DELEGATE_RESEARCH_SUBTASKS
            and is_research_delegate(state.get("tool_definitions", {}).get(name))
            and isinstance(result.data, Mapping)
            and "research_evidence" in result.data
        ):
            return None
        budget = ContextBudgetConfig(**state["runtime"]["context_budget"])
        try:
            return await self._tool_artifacts().stage(
                name=name,
                result=result,
                config=config,
                budget=budget.max_tool_result_tokens,
                manifests=manifests,
            )
        except (OSError, ValueError):
            # Projection failure cannot change an already committed action's
            # execution status or provide a dangling pointer to the model.
            payload = _bounded_tool_result(
                result, max_tool_result_tokens=budget.max_tool_result_tokens
            )
            payload["artifact_error"] = "ARTIFACT_UNAVAILABLE"
            return payload

    async def _stage_results(self, state, calls, observations):
        # Both approved and automatic reads publish their checkpoint here.
        counts = {}
        if "turn_transcript" not in state and getattr(self.run, "thread_id", None):
            registry = deepcopy(state.get("turn_evidence_registry", {}))
            for call in calls:
                name = call["name"]
                definition = state.get("tool_definitions", {}).get(name)
                if (
                    name in RAG_EVIDENCE_TOOL_IDENTITIES
                    and isinstance(definition, ToolDefinition)
                    and definition.identity == name
                    and definition.source_kind is ToolSourceKind.BUILTIN
                ):
                    result = _checkpoint_tool_result(observations.get(call["tool_call_id"]))
                    if result.status is ToolResultStatus.SUCCESS:
                        record_read(registry, name, result.data)
            if registry:
                counts["turn_evidence_registry"] = registry
        if getattr(self, "_read_budget", None) is not None:
            counts["physical_read_count"] = read_budget(self, state).used
        config = state.get("runtime", {}).get("tool_output_offload")
        if not isinstance(config, Mapping) or config.get("enabled") is not True:
            return counts
        staged = dict(state.get("staged_tool_artifacts", {}))
        manifests = dict(state.get("offloaded_tool_outputs", {}))
        table_only = self._wants_warehouse_table(state)
        tables = dict(state.get("staged_table_evidence", {}))
        for call in calls:
            call_id = call["tool_call_id"]
            if call_id not in observations:
                continue
            result = _checkpoint_tool_result(observations[call_id])
            # The action node may revisit reads already staged in this batch.
            if call_id in staged and result.data is None:
                continue
            # Only a validated projection of the original read may ground a table.
            # Never reconstruct it from an artifact preview or remote metadata.
            candidate = self._table_candidate(state, call, result) if table_only else None
            payload = await self._stage_observation(state, call["name"], result, manifests)
            if payload is not None:
                if candidate is not None:
                    tables[call_id] = candidate
                staged[call_id] = payload
                observations[call_id] = replace(result, data=None)
        return {
            **counts,
            "staged_tool_artifacts": staged,
            "offloaded_tool_outputs": manifests,
            **({"staged_table_evidence": tables} if tables else {}),
        }

    async def read_execute(self, state: AgentRunState) -> dict[str, Any]:
        stopped = await self._stop_if_requested()
        if stopped is not None:
            return stopped
        calls = state.get("pending_tool_calls", [])
        budget = read_budget(self, state)
        trusted_history = is_thread_history_search(
            state.get("tool_definitions", {}).get(THREAD_HISTORY_SEARCH)
        )
        planning_calls = [c for c in calls if is_planner(state, c["name"])]
        searches = [c for c in calls if is_tool_search(state, c["name"])]
        delegations = [c for c in calls if c["name"] == DELEGATE_RESEARCH_SUBTASKS]
        trusted_delegate = is_research_delegate(
            state.get("tool_definitions", {}).get(DELEGATE_RESEARCH_SUBTASKS)
        )
        notes_update = {}
        mcp_manifests = {}
        history_ids: list[UUID] = []
        inherited = None if "turn_transcript" in state else {}

        async def execute_one(call: dict[str, Any]) -> tuple[str, ToolResult]:
            # Pure catalog/plan updates and delegation scheduling do not access
            # a physical source. A coordinator must never wait holding a slot.
            local = (
                (trusted_delegate and call["name"] == DELEGATE_RESEARCH_SUBTASKS)
                or is_planner(state, call["name"])
                or is_tool_search(state, call["name"])
            )
            admission = nullcontext() if local else budget.admit(self, state)
            async with admission as refusal:
                if refusal is not None:
                    return call["tool_call_id"], refusal
                if local and await self._stop_if_requested() is not None:
                    return call["tool_call_id"], ToolResult.failure(
                        "RUN_CANCELLED", "The run was cancelled before tool execution."
                    )
                if (
                    local
                    or (trusted_history and call["name"] == THREAD_HISTORY_SEARCH)
                    or self._is_artifact_reader(state, call["name"])
                ):
                    await verify_actor(self)
                started = time.perf_counter()
                await self._emit(
                    AgentEventType.TOOL_STARTED,
                    {
                        "tool_call_id": call["tool_call_id"],
                        "tool_identity": call["name"],
                    },
                )
                try:
                    if not local and budget.binding_failure:
                        result = ToolResult.failure(
                            budget.binding_failure, "Evaluation binding rejected."
                        )
                    elif trusted_history and call["name"] == THREAD_HISTORY_SEARCH:
                        result = await self._search_thread_history(
                            call["arguments"],
                            workspace_id=UUID(self.context.workspace_id),
                            state=state,
                            source_ids=history_ids,
                            dependencies=inherited,
                        )
                    elif is_tool_search(state, call["name"]):
                        if len(searches) != 1:
                            result = ToolResult.failure(
                                "TOOL_ARGUMENT_INVALID", "Search once per round."
                            )
                        else:
                            result, update = search_catalog(state, call["arguments"])
                            if "tool_definitions" in update:
                                domain_policies(self.service).research.register(
                                    state["spec"], update["tool_definitions"]
                                )
                            notes_update.update(update)
                    elif is_planner(state, call["name"]):
                        if len(planning_calls) != 1:
                            result = ToolResult.failure(
                                "PLAN_REVISION_CONFLICT", "Submit a single plan per round."
                            )
                        else:
                            result, candidate = propose(state["working_state"], call["arguments"])
                            if candidate:
                                notes_update["working_state"] = candidate
                    elif self._is_artifact_reader(state, call["name"]):
                        slice_data = await self._read_scoped_artifact(
                            state,
                            call["arguments"],
                            source_ids=history_ids,
                            budget=ContextBudgetConfig(
                                **state["runtime"]["context_budget"]
                            ).max_tool_result_tokens,
                        )
                        if "error_code" in slice_data:
                            result = ToolResult.failure(
                                str(slice_data["error_code"]),
                                str(slice_data.get("message", "Artifact read failed.")),
                            )
                        else:
                            result = ToolResult.success(slice_data)
                    elif trusted_delegate and call["name"] == DELEGATE_RESEARCH_SUBTASKS:
                        if len(delegations) != 1:
                            result = ToolResult.failure(
                                "INVALID_SUBTASKS", "Combine parallel workers into one delegation."
                            )
                        else:
                            result = await self._execute_research_subagents(
                                state, call["arguments"]
                            )
                    else:
                        with mcp_call_scope(self, state, call) as attachments:
                            result = await self._execute_published_read(state, call)
                        if result.status is ToolResultStatus.SUCCESS:
                            mcp_manifests.update(attachments)
                except AgentHubError as error:
                    if error.code in {
                        "RUN_ACTOR_ACCESS_REVOKED",
                        "RUN_CANCELLED",
                        "RUN_EXECUTION_LEASE_LOST",
                    }:
                        raise
                    result = ToolResult.failure(error.code, error.message)
                except Exception:
                    result = ToolResult.failure(
                        "TOOL_EXECUTION_FAILED", "The tool execution failed."
                    )
                if trusted_delegate and delegations and result.error_code in _BINDING_FAILURES:
                    budget.binding_failure = budget.binding_failure or result.error_code
                await self._emit(
                    AgentEventType.TOOL_COMPLETED,
                    {
                        "tool_call_id": call["tool_call_id"],
                        "tool_identity": call["name"],
                        "status": result.status.value,
                        "error_code": result.error_code,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                        "evidence_refs": json.dumps(list(result.evidence_refs)),
                    },
                )
                if result.status is ToolResultStatus.ERROR:
                    await self._emit(
                        AgentEventType.TOOL_FAILED,
                        {
                            "tool_call_id": call["tool_call_id"],
                            "tool_identity": call["name"],
                            "error_code": result.error_code,
                            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                        },
                    )
                return call["tool_call_id"], result

        model_step = await self._auxiliary_receipt_step(state, calls)
        # Bound the whole batch, including tasks queued behind a read slot.
        # A refusal joins all siblings before the lease can be released.
        async with cancellable_dispatch(self):
            with capture_auxiliary_model_calls(
                allow_unpriced=state["runtime"].get("max_cost_micro_usd") is None
            ) as auxiliary:
                tasks = [asyncio.create_task(execute_one(call)) for call in calls]
                try:
                    pairs = await asyncio.gather(*tasks)
                except BaseException:
                    # No sibling may keep making unaccounted model calls after
                    # this execution segment has released its lease and ledger.
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
                finally:
                    self.usage_records = [*state.get("usage_records", []), *auxiliary.records]
        definitions = state.get("tool_definitions", {})
        for call, (_, result) in zip(calls, pairs, strict=True):
            definition = definitions.get(call["name"])
            # Never copy untrusted MCP result metadata into a business trace.
            if (
                call["name"] == "search_knowledge"
                and definition is not None
                and definition.retrieval_config.get("evidence_set_selector")
                in (*PRODUCT_MODEL_SELECTORS, *LOCAL_EVIDENCE_SELECTORS)
                and definition.source_kind.value == "BUILTIN"
                and isinstance(result.data, Mapping)
            ):
                for receipt in result.data.get("evidence_selection", []):
                    await self.step(
                        "EVIDENCE_SELECTION",
                        "SUCCEEDED",
                        {
                            key: receipt[key]
                            for key in (
                                "snapshot_id",
                                "selector",
                                "status",
                                "reason",
                                "candidate_count",
                                "selected_count",
                                "admitted_count",
                                "tier",
                                "arm",
                                "route_defaulted",
                            )
                            if key in receipt
                        },
                    )
        await self._record_auxiliary_attempts(auxiliary.records, model_step)
        domain_policies(self.service).support.observe_reads(self, calls, pairs)
        delegated = {}
        if trusted_delegate and len(delegations) == 1:
            from packages.agent_runtime.research_receipts import coordinator_receipt

            for call, (_, result) in zip(calls, pairs, strict=True):
                if call["name"] == DELEGATE_RESEARCH_SUBTASKS:
                    delegated = coordinator_receipt(
                        result.data, result.status is ToolResultStatus.SUCCESS
                    )
        await self.step(
            "TOOL_EXECUTE",
            "SUCCEEDED",
            {
                **delegated,
                "tool_count": len(calls),
                "tool_identities": [call["name"] for call in calls],
                "tool_call_ids": [call["tool_call_id"] for call in calls],
                # Per-call outcome: a single failing tool must not be hidden behind the
                # batch-level SUCCEEDED status.  Only identity/status/error code is kept.
                "tool_results": [
                    {
                        "tool_call_id": call_id,
                        "tool_identity": next(
                            (call["name"] for call in calls if call["tool_call_id"] == call_id),
                            None,
                        ),
                        "status": result.status.value,
                        "error_code": result.error_code,
                    }
                    for call_id, result in pairs
                ],
            },
        )
        observations = dict(pairs)
        if mcp_manifests:
            state = {
                **state,
                "offloaded_tool_outputs": {
                    **state.get("offloaded_tool_outputs", {}),
                    **mcp_manifests,
                },
            }
        await self._record_artifacts(
            calls,
            observations,
            model_round=state.get("model_round_count", 0),
            runtime_only={
                call["name"]
                for call in calls
                if (trusted_history and call["name"] == THREAD_HISTORY_SEARCH)
                or self._is_artifact_reader(state, call["name"])
                or is_planner(state, call["name"])
            },
        )
        # search_tools publishes the next catalog in this same node update.
        # Carry both positive and negative decisions across the checkpoint.
        if delegations:
            notes_update["proposed_tool_calls"] = [
                {**call, "_research_delegate": trusted_delegate}
                if call["name"] == DELEGATE_RESEARCH_SUBTASKS
                else call
                for call in state.get("proposed_tool_calls", calls)
            ]
        staged = await self._stage_results(state, calls, observations)
        if inherited:
            inherit_sources(staged.setdefault("turn_evidence_registry", {}), inherited)
        if history_ids:
            notes_update["history_search_run_ids"] = sorted(
                set(state.get("history_search_run_ids", ())).union(history_ids)
            )
            proofs = dict(state.get("history_result_proofs", {}))
            for call, (call_id, result) in zip(calls, pairs, strict=True):
                if result.status is not ToolResultStatus.SUCCESS or not isinstance(
                    result.data, Mapping
                ):
                    continue
                search = trusted_history and call["name"] == THREAD_HISTORY_SEARCH
                if search:
                    if not result.data["turns"]:
                        continue
                elif not (
                    self._is_artifact_reader(state, call["name"])
                    and str(result.data.get("artifact_ref", "")).startswith("history-")
                ):
                    continue
                payload = staged.get("staged_tool_artifacts", {}).get(call_id)
                if payload is None:
                    payload = _bounded_tool_result(
                        result,
                        max_tool_result_tokens=ContextBudgetConfig(
                            **state["runtime"]["context_budget"]
                        ).max_tool_result_tokens,
                    )
                record_history_result(proofs, call, result.data, payload, search=search)
            notes_update["history_result_proofs"] = proofs
        return {
            **staged,
            **notes_update,
            **{
                key: state[key]
                for key in (
                    "rag_evidence_registry",
                    "rag_evidence_sequence",
                    "research_sessions",
                    "offloaded_tool_outputs",
                )
                if key in state and key not in staged
            },
            "executed_observations": {**state.get("executed_observations", {}), **observations},
            "usage_records": self.usage_records,
        }

    async def _auxiliary_receipt_step(self, state, calls):
        # Only built-in knowledge selectors can dispatch an auxiliary model.
        # The usage capture forbids those unpriced attempts on capped runs.
        if state.get("runtime", {}).get("max_cost_micro_usd") is None and any(
            call["name"] == "search_knowledge" for call in calls
        ):
            definition = state.get("tool_definitions", {}).get("search_knowledge")
            if (
                definition is not None
                and definition.source_kind is ToolSourceKind.BUILTIN
                and definition.retrieval_config.get("evidence_set_selector") in AUXILIARY_SELECTORS
            ):
                return await self._model_receipt_step()
        return self.step

    async def _record_auxiliary_attempts(self, records, model_step):
        for attempt in records:
            await model_step(
                "AUXILIARY_MODEL",
                "SUCCEEDED" if attempt["attempt_status"] == "SUCCEEDED" else "FAILED",
                {
                    "provider": attempt["provider"],
                    "model": attempt["model"],
                    "usage_source": attempt["source"],
                    "attempt_status": attempt["attempt_status"],
                    "cost_status": "REPORTED" if attempt.get("cost") is not None else "UNKNOWN",
                    **(attempt["usage"] or {}),
                },
            )

    async def _record_artifacts(
        self,
        calls: list[dict[str, Any]],
        observations: dict[str, ToolResult],
        *,
        model_round: int = 0,
        runtime_only: set[str] | None = None,
    ) -> None:
        """Offer the successful read results to the work layer.

        Only successful calls, only their returned data, and only when the run
        belongs to a thread. A failure here is swallowed: an artifact is a
        by-product of the run, and losing one must never turn a successful run
        into a failed one.
        """

        thread_id = getattr(self.run, "thread_id", None)
        recorder = self.service.artifact_recorder
        if thread_id is None or recorder is None:
            return
        recorded: list[RecordedToolCall] = []
        for ordinal, call in enumerate(calls):
            # Looking something up in the thread produced nothing new; the turn
            # it found is already in the thread.
            if runtime_only and call["name"] in runtime_only:
                continue
            result = observations.get(call["tool_call_id"])
            if result is None or result.status is not ToolResultStatus.SUCCESS:
                continue
            if not isinstance(result.data, dict):
                continue
            recorded.append(
                RecordedToolCall(
                    tool_identity=call["name"],
                    tool_call_id=call["tool_call_id"],
                    step_sequence=self.sequence,
                    arguments=dict(call.get("arguments") or {}),
                    data=result.data,
                    logical_call_id=canonical_json_hash(
                        {
                            "schema": 1,
                            "model_round": model_round,
                            "proposal_ordinal": call.get("proposal_ordinal", ordinal),
                            "tool_identity": call["name"],
                        }
                    ),
                )
            )
        if not recorded:
            return
        try:
            await recorder.record(
                workspace_id=self.run.workspace_id,
                thread_id=thread_id,
                run_id=self.run.id,
                created_by=self.run.created_by,
                calls=tuple(recorded),
            )
        except Exception:
            logger.warning("artifact recording failed for run %s", self.run.id, exc_info=True)
