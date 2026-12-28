"""Project untrusted results and register only delivered retrieval evidence."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from packages.agent_runtime.analysis_table import table_evidence
from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextBudgetConfig,
    project_research_result,
)
from packages.agent_runtime.evidence_registry import (
    RAG_EVIDENCE_TOOL_IDENTITIES,
    RESEARCH_TOOL,
    visible_evidence_registry,
)
from packages.agent_runtime.history_checkpoint import summary_boundary_marker
from packages.agent_runtime.history_rag_projection import history_search_view
from packages.agent_runtime.rag_evidence import project_local_records, project_rag_evidence_payload
from packages.agent_runtime.runtime_domains import is_research_delegate
from packages.agent_runtime.runtime_projection import (
    _TERMINAL_TOOL_ERRORS,
    AgentRunState,
    _bounded_tool_result,
    _checkpoint_tool_result,
    _is_uncertain_action_failure,
)
from packages.agent_runtime.support_facts import support_observation
from packages.agent_runtime.work_layer import RecordedToolCall
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.contracts import LOCAL_EVIDENCE_SELECTORS
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.model_gateway.contracts import ModelMessage
from packages.tools.contracts import (
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolResultStatus,
    ToolSourceKind,
)
from packages.wiki.evidence_envelope import envelope_violation

logger = logging.getLogger(__name__)


class _RuntimeGraphObservationMixin:
    def _table_candidate(self, state, call, result: ToolResult) -> dict[str, Any] | None:
        definition = state.get("tool_definitions", {}).get(call["name"])
        if (
            result.status is not ToolResultStatus.SUCCESS
            or not isinstance(definition, ToolDefinition)
            or definition.effect is not ToolEffect.READ
            or not isinstance(result.data, dict)
        ):
            return None
        return table_evidence(
            RecordedToolCall(
                call["name"],
                call["tool_call_id"],
                self.sequence,
                dict(call.get("arguments") or {}),
                result.data,
            ),
            self.run.id,
            v2=state["runtime"]["analysis_answer_policy"] == "grounded_table_v2",
        )

    async def observation(self, state: AgentRunState) -> dict[str, Any]:
        pre = state.get("pre_observations", {})
        executed = state.get("executed_observations", {})
        definitions = state.get("tool_definitions", {})
        messages = list(state["messages"])
        transcript = list(state.get("turn_transcript", []))
        turn_registry = dict(state.get("turn_evidence_registry", {}))
        pending_research = None
        observations: list[dict[str, Any]] = []
        rag_registry = dict(state.get("rag_evidence_registry", {}))
        rag_sequence = state.get("rag_evidence_sequence", 0)
        offloaded_outputs = dict(state.get("offloaded_tool_outputs", {}))
        staged = state.get("staged_tool_artifacts", {})
        compact_updated = False
        # Keep the first terminal failure unless a trusted delegation needs reconciliation.
        terminal_code = state.get("failure_code")
        table_only = self._wants_warehouse_table(state)
        table_sources = list(state.get("analysis_table_sources", []))
        table_blocked = state.get("analysis_table_blocked", False)
        for call in state.get("proposed_tool_calls", []):
            result = _checkpoint_tool_result(
                pre.get(call["tool_call_id"], executed.get(call["tool_call_id"]))
            )
            trusted_delegate = (
                call["name"] == RESEARCH_TOOL
                and call["tool_call_id"] not in pre
                and (
                    call["_research_delegate"] is True
                    if "_research_delegate" in call
                    else is_research_delegate(definitions.get(RESEARCH_TOOL))
                )
            )
            if trusted_delegate and result.error_code == "UNKNOWN_OUTCOME":
                terminal_code = result.error_code
            elif terminal_code is None and result.error_code in _TERMINAL_TOOL_ERRORS:
                terminal_code = result.error_code
            budget = ContextBudgetConfig(**state["runtime"]["context_budget"])
            definition = definitions.get(call["name"])
            if table_only:
                if result.status is not ToolResultStatus.SUCCESS:
                    table_blocked = True
                else:
                    call_id = call["tool_call_id"]
                    if call_id in staged and call_id not in pre:
                        candidate = state.get("staged_table_evidence", {}).get(call_id)
                    else:
                        candidate = self._table_candidate(state, call, result)
                    if candidate is not None and candidate not in table_sources:
                        table_sources.append(candidate)
            configured_bytes = (
                definition.retrieval_config.get("context_budget_bytes")
                if isinstance(definition, ToolDefinition)
                else None
            )
            payload = None
            history_records = False
            nested = (
                call["name"] == RESEARCH_TOOL
                and isinstance(result.data, Mapping)
                and "research_evidence" in result.data
            )
            if nested:
                # The reads node already registered this batch. Only unused, private
                # bindings can back a new delegation, never worker-supplied refs.
                if pending_research is None:
                    original = state.get("rag_evidence_registry", {})
                    prior = visible_evidence_registry(state["messages"], original)
                    pending_research = {k: v for k, v in original.items() if k not in prior}
                compact_updated = True
                payload = {"status": result.status.value, "trust": "UNTRUSTED", "truncated": True}
                if trusted_delegate and result.status is ToolResultStatus.SUCCESS:
                    raw = {"status": "SUCCESS", "trust": "UNTRUSTED", "data": result.data}
                    try:
                        source = ModelMessage(
                            role="tool",
                            name=RESEARCH_TOOL,
                            tool_call_id=call["tool_call_id"],
                            content=json.dumps(raw, allow_nan=False),
                        )
                        verified = visible_evidence_registry([source], pending_research)
                    except (AgentHubError, ValueError, TypeError):
                        verified = {}
                    if verified:
                        for key in verified:
                            del pending_research[key]
                        payload = (
                            project_research_result(
                                raw,
                                budget.max_tool_result_tokens,
                                ApproxTokenEstimator(),
                                budget.max_retrieval_tokens,
                            )
                            or payload
                        )
            if (
                call["name"] in RAG_EVIDENCE_TOOL_IDENTITIES
                and isinstance(definition, ToolDefinition)
                and definition.identity in RAG_EVIDENCE_TOOL_IDENTITIES
                and definition.source_kind is ToolSourceKind.BUILTIN
                and result.status is ToolResultStatus.SUCCESS
            ):
                # Retrieval observations are bounded by the evidence pool and
                # the lossless pair-preserving projection. An unconfigured tool
                # used to fall through to the generic JSON prefix preview,
                # which spends most of the budget on reference metadata and
                # cuts records mid-string (the measured worst delivery tier).
                # The admission layer later re-projects this payload against
                # the same pool minus the tool message's own metadata (name +
                # tool_call_id, ~25-35 bytes); reserving that overhead here
                # keeps a last record that just fits from being re-cut there.
                _metadata_headroom = 64
                if type(configured_bytes) is int and 2 <= configured_bytes <= 64_000:
                    evidence_budget = min(configured_bytes, budget.max_retrieval_tokens)
                    if configured_bytes > budget.max_retrieval_tokens:
                        # Two-layer budget trap: a tool-level budget above the
                        # runtime evidence pool is silently clamped. Surface it
                        # so the misconfiguration is diagnosable in production.
                        logger.warning(
                            "search_evidence_budget_clamped_to_runtime_pool",
                            extra={
                                "configured_bytes": configured_bytes,
                                "max_retrieval_tokens": budget.max_retrieval_tokens,
                            },
                        )
                else:
                    evidence_budget = budget.max_retrieval_tokens
                evidence_budget = max(2, evidence_budget - _metadata_headroom)
                projected = None
                # query_wiki has no legacy delivery mode to preserve: its
                # output always goes through the registry projection, where
                # the envelope validator refuses any WIKI_DERIVED record that
                # arrives without its full publication identity.
                wiki_tool = definition.identity == "query_wiki"
                if (
                    wiki_tool
                    or definition.retrieval_config.get("evidence_projection") == "compact_v1"
                ):
                    compact_updated = True
                    if (
                        type(rag_sequence) is int
                        and 0 <= rag_sequence < 99_999
                        and isinstance(result.data, Mapping)
                        and isinstance(result.data.get("results"), list)
                        and len(result.data["results"]) <= 10
                        and isinstance(result.data.get("evidence_refs"), list)
                    ):
                        rag_sequence += 1
                        citation_prefix = f"R{rag_sequence:05d}E"
                        if "turn_transcript" in state:
                            citation_prefix = f"T{self.run.id.hex[:20]}R{rag_sequence:05d}E"
                        plan = assemble_evidence_plan(
                            result.data["results"],
                            result.data["evidence_refs"],
                            budget=evidence_budget,
                            estimator=ApproxTokenEstimator().estimate,
                            citation_prefix=citation_prefix,
                            record_validator=envelope_violation if wiki_tool else None,
                            allow_shared_references=wiki_tool,
                            server_state=(
                                {
                                    key: result.data[key]
                                    for key in (
                                        "route",
                                        "insufficient_evidence",
                                        "supplemental_required",
                                        "conflict_count",
                                        "degraded",
                                        "degraded_reason",
                                    )
                                    if key in result.data
                                }
                                if wiki_tool
                                else None
                            ),
                        )
                        if plan is not None and not set(plan.registry).intersection(rag_registry):
                            projected = plan.payload
                            rag_registry.update(plan.registry)
                            if "turn_transcript" in state:
                                turn_registry.update(plan.registry)
                elif (
                    definition.identity == "search_knowledge"
                    and definition.retrieval_config.get("evidence_set_selector")
                    in LOCAL_EVIDENCE_SELECTORS
                ):
                    projected = project_local_records(
                        {"status": "SUCCESS", "trust": "UNTRUSTED", "data": result.data},
                        evidence_budget,
                        ApproxTokenEstimator(),
                        byte_limit=configured_bytes,
                        anchored=definition.retrieval_config["evidence_set_selector"]
                        == "anchored_links_v1",
                    )
                    history_records = projected is not None
                else:
                    projected = project_rag_evidence_payload(
                        {
                            "status": result.status.value,
                            "trust": "UNTRUSTED",
                            "data": result.data,
                        },
                        evidence_budget,
                        ApproxTokenEstimator(),
                    )
                    history_records = projected is not None and call["name"] == "search_knowledge"
                if projected is not None:
                    payload = projected
                else:
                    # Distinguish a payload the projection rejected from a
                    # legitimate empty result: both used to surface as the
                    # same truncated SUCCESS marker, which reads to the model
                    # as "nothing found" even when the tool did return data.
                    payload = {
                        "status": "SUCCESS",
                        "trust": "UNTRUSTED",
                        "truncated": True,
                        "evidence_projection": "FAILED",
                    }
            if payload is None and call["tool_call_id"] not in pre:
                payload = staged.get(call["tool_call_id"])
                if payload is None:
                    payload = await self._stage_observation(
                        state, call["name"], result, offloaded_outputs
                    )
            if payload is None:
                payload = _bounded_tool_result(
                    result, max_tool_result_tokens=budget.max_tool_result_tokens
                )
            elif result.approval_decision is not None and result.approval_execution is not None:
                payload = {
                    **dict(payload),
                    "approval_decision": result.approval_decision,
                    "approval_execution": result.approval_execution,
                }
            if (
                state["runtime"].get("support_answer_policy") == "support_facts_v1"
                and definition is not None
            ):
                payload = support_observation(payload, definition, budget.max_tool_result_tokens)
            payload_text = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            observations.append(
                {"tool_call_id": call["tool_call_id"], "status": result.status.value}
            )
            messages.append(
                ModelMessage(
                    role="tool",
                    name=call["name"],
                    tool_call_id=call["tool_call_id"],
                    content=payload_text,
                )
            )
            if "turn_transcript" in state:
                if history_records:
                    try:
                        view, entries = history_search_view(
                            messages[-1], payload, run_id=self.run.id, ordinal=len(transcript)
                        )
                        if entries.keys() & turn_registry.keys():
                            raise ValueError("Duplicate historical citation")
                    except ValueError:
                        # Keep the current request unchanged. An incomplete exchange
                        # must block replay, never become a successful empty search.
                        view = replace(messages[-1], content='{"truncated":true}')
                    else:
                        turn_registry.update(entries)
                    transcript.append(view)
                    continue
                # History reauthorizes direct RAG calls only. Preserve the tool
                # exchange but never replay delegated snippets or their handles.
                transcript.append(
                    replace(
                        messages[-1],
                        content=json.dumps(
                            {
                                "status": result.status.value,
                                "trust": "UNTRUSTED",
                                "truncated": True,
                            }
                        ),
                    )
                    if nested
                    else messages[-1]
                )
        if pending_research is not None:
            rag_registry = visible_evidence_registry(messages, rag_registry)
        await self.step(
            "OBSERVATION",
            "FAILED" if terminal_code else "SUCCEEDED",
            {
                "tool_count": len(observations),
                "observations": observations,
                "error_code": terminal_code,
            },
        )
        return {
            "messages": messages,
            **({"turn_transcript": transcript} if "turn_transcript" in state else {}),
            **(
                {"turn_evidence_registry": turn_registry}
                if "turn_transcript" in state and (compact_updated or turn_registry)
                else {}
            ),
            **(
                {"analysis_table_sources": table_sources, "analysis_table_blocked": table_blocked}
                if table_only
                else {}
            ),
            "tool_observations": observations,
            "staged_tool_artifacts": {},
            "staged_table_evidence": {},
            **({"offloaded_tool_outputs": offloaded_outputs} if offloaded_outputs else {}),
            "pending_tool_calls": [],
            "proposed_tool_calls": [],
            "pre_observations": {},
            "executed_observations": {},
            "failure_code": terminal_code,
            **(
                {"run_status": "NEEDS_ATTENTION"}
                if _is_uncertain_action_failure(terminal_code)
                else {}
            ),
            **(
                {"summary_boundary": summary_boundary_marker(state.get("model_round_count", 0))}
                if terminal_code is None
                and state.get("history_checkpoint_binding") is not None
                and state.get("runtime", {}).get("summary_policy", {}).get("enabled") is True
                else {}
            ),
            **(
                {"rag_evidence_registry": rag_registry, "rag_evidence_sequence": rag_sequence}
                if compact_updated
                else {}
            ),
        }
