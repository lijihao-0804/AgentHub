"""Governed Master-Slave (Orchestrator-Workers) subagent runtime for Research Assistant.

Design principles (inspired by Anthropic Multi-Agent Research System, OpenAI
Agents-as-Tools, and ByteDance DeerFlow):
1. Agents-as-Tools: the Lead Research Agent delegates via a single governed
   READ-only tool (``delegate_research_subtasks``), keeping control, synthesis,
   and auditability in the parent run.
2. Strict Context Isolation: every worker starts with a fresh, empty message
   history (template system prompt + scoped objective only). Bulky search
   results and paper passages stay inside the worker's isolated context; only
   the distilled, citation-grounded summary returns to the Lead Agent.
3. Read-Only & Non-Recursive by Construction: worker templates may only bind
   whitelisted READ tools already authorized for the parent run, never WRITE
   tools and never ``delegate_research_subtasks`` itself (depth <= 1).
4. Bounded Budget & Cascading Cancellation: enforced by ``SubagentManager``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from packages.agent_runtime.subagent_contract import (
    MAX_SUBAGENT_DEPTH,
    SubagentManager,
    SubagentTemplate,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.text import search_terms
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelToolDefinition,
)
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolResultStatus,
    ToolRisk,
    ToolSourceKind,
)

DELEGATE_RESEARCH_SUBTASKS = "delegate_research_subtasks"
_DELEGATE_TOOL_REV_ID = UUID("00000000-0000-0000-0000-00000000a009")

MAX_RESEARCH_SUBTASKS_PER_CALL = 3
DEFAULT_SUBAGENT_BUDGET_MICRO_USD = 500_000  # USD 0.50 per worker
DEFAULT_PARENT_DELEGATION_BUDGET_MICRO_USD = 2_000_000  # USD 2.00 per delegation
DEFAULT_PER_WORKER_TIMEOUT_SECONDS = 45.0
DEFAULT_WORKER_TEXT_CHAR_CAP = 1_200
_COMPACTABLE_TEXT_KEYS = frozenset({"text", "abstract", "content", "body", "snippet"})

ROLE_PAPER_DISCOVERY = "paper_discovery"
ROLE_PAPER_READER = "paper_reader"
ROLE_CITATION_VERIFIER = "citation_verifier"

_DISCOVERY_TOOL_TAILS = frozenset(
    {"search_papers", "get_paper", "search_arxiv", "search_europepmc", "get_topic_trend"}
)
_READER_TOOL_TAILS = frozenset({"search_knowledge", "fetch_sections", "get_paper"})
_VERIFIER_TOOL_TAILS = frozenset(
    {"get_paper", "get_citations", "get_references", "verify_citations"}
)

_ALL_RESEARCH_TOOL_TAILS = _DISCOVERY_TOOL_TAILS | _READER_TOOL_TAILS | _VERIFIER_TOOL_TAILS

_ROLE_PROMPTS: dict[str, str] = {
    ROLE_PAPER_DISCOVERY: (
        "You are a read-only literature discovery subagent. Use at most 1-2 focused "
        "tool calls for the assigned objective, stop immediately once verified records "
        "are retrieved, and reply in <= 120 words as compact bullet points listing ONLY "
        "retrieved papers with exact paper_id, title, year, citation_count, and key "
        "metrics. Never invent a paper or field."
    ),
    ROLE_PAPER_READER: (
        "You are a read-only paper analysis subagent. Use at most 1-2 focused tool calls "
        "to inspect bound workspace papers/passages for the assigned objective, stop "
        "immediately once key evidence is retrieved, and reply in <= 120 words as compact "
        "bullet points with exact paper_id and chunk_id next to every claim. Never "
        "fabricate details."
    ),
    ROLE_CITATION_VERIFIER: (
        "You are a read-only citation verification subagent. Use at most 1-2 focused "
        "tool calls to verify metadata, references, or citations, then reply in <= 100 "
        "words with exact paper_ids and explicitly mark any missing or unverified fields."
    ),
}

_ROLE_TOOL_TAILS: dict[str, frozenset[str]] = {
    ROLE_PAPER_DISCOVERY: _DISCOVERY_TOOL_TAILS,
    ROLE_PAPER_READER: _READER_TOOL_TAILS,
    ROLE_CITATION_VERIFIER: _VERIFIER_TOOL_TAILS,
}

WorkerModelCallable = Callable[[ModelRequest], Awaitable[ModelResponse]]
WorkerToolExecutor = Callable[[str, dict[str, Any], str], Awaitable[ToolResult]]
WorkerToolResultCallback = Callable[[str, dict[str, Any], str, ToolResult], Awaitable[None]]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WorkerExecutionTrace:
    subagent_id: str
    template_id: str
    objective: str
    status: str
    summary: str
    steps: int
    tool_calls: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    raw_tool_output_bytes: int
    returned_summary_bytes: int
    cost_micro_usd: int
    context_isolated: bool = True
    offloaded_artifact_ref: str | None = None


def _tool_tail(identity: str) -> str:
    return identity.rsplit(".", 1)[-1]


def has_research_read_tools(tool_definitions: Mapping[str, ToolDefinition]) -> bool:
    return any(
        defn.effect is ToolEffect.READ and _tool_tail(defn.identity) in _ALL_RESEARCH_TOOL_TAILS
        for defn in tool_definitions.values()
    )


def delegate_research_subtasks_definition() -> ToolDefinition:
    """Governed READ-only meta-tool exposing parallel isolated research workers."""
    return ToolDefinition(
        identity=DELEGATE_RESEARCH_SUBTASKS,
        revision_id=_DELEGATE_TOOL_REV_ID,
        spec_hash="builtin:delegate_research_subtasks:v1",
        description=(
            "Delegate 1 to 3 independent read-only research subtasks to isolated worker "
            "subagents in parallel (e.g., comparing multiple papers, searching multiple "
            "angles, or verifying citations). Each worker runs in its own clean context "
            "window so raw passages and search dumps do not bloat your context, and "
            "returns a concise, evidence-cited summary. Do NOT use this for simple "
            "single-paper ID lookups."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "subtasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_RESEARCH_SUBTASKS_PER_CALL,
                    "description": "Independent read-only subtasks to run concurrently.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {
                                "type": "string",
                                "enum": [
                                    ROLE_PAPER_DISCOVERY,
                                    ROLE_PAPER_READER,
                                    ROLE_CITATION_VERIFIER,
                                ],
                                "description": "Specialized read-only worker role.",
                            },
                            "objective": {
                                "type": "string",
                                "minLength": 5,
                                "maxLength": 1500,
                                "description": (
                                    "Self-contained task instruction for this isolated worker."
                                ),
                            },
                            "scope_hint": {
                                "type": "string",
                                "maxLength": 400,
                                "description": (
                                    "Optional paper_id, year range, or dimension to focus on."
                                ),
                            },
                        },
                        "required": ["role", "objective"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["subtasks"],
            "additionalProperties": False,
        },
        effect=ToolEffect.READ,
        risk_level=ToolRisk.LOW,
        approval_policy=ToolApprovalPolicy.NEVER,
        timeout_seconds=120,
        source_kind=ToolSourceKind.BUILTIN,
    )


def build_research_subagent_templates(
    parent_tools: Mapping[str, ToolDefinition],
    *,
    model_profile: str = "inherit",
    max_steps: int = 4,
    max_cost_micro_usd: int = DEFAULT_SUBAGENT_BUDGET_MICRO_USD,
) -> tuple[SubagentTemplate, ...]:
    """Build strictly read-only worker templates filtered to parent's bound READ tools."""
    read_only_tools = [
        defn
        for defn in parent_tools.values()
        if defn.effect is ToolEffect.READ and defn.identity != DELEGATE_RESEARCH_SUBTASKS
    ]
    all_read_names = tuple(sorted(defn.identity for defn in read_only_tools))
    templates: list[SubagentTemplate] = []
    for role, tails in _ROLE_TOOL_TAILS.items():
        matched = tuple(
            sorted(defn.identity for defn in read_only_tools if _tool_tail(defn.identity) in tails)
        )
        # Fall back to all parent read-only research tools if a specific tail wasn't bound,
        # while still strictly forbidding WRITE tools and recursive delegation.
        allowed = matched or all_read_names
        templates.append(
            SubagentTemplate(
                template_id=role,
                model_profile=model_profile,
                system_prompt=_ROLE_PROMPTS[role],
                allowed_tools=allowed,
                max_steps=max(1, min(int(max_steps), 6)),
                max_cost_micro_usd=max_cost_micro_usd,
            )
        )
    return tuple(templates)


def _extract_evidence_refs(data: Any) -> list[str]:
    """Extract verifiable paper_id / chunk_id identifiers from a tool result payload."""
    refs: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str) and val.strip() and val.strip() not in seen:
            seen.add(val.strip())
            refs.append(val.strip())

    def _walk(node: Any, depth: int = 0) -> None:
        if depth > 4:
            return
        if isinstance(node, Mapping):
            for key in ("paper_id", "chunk_id", "evidence_id"):
                _add(node.get(key))
            for val in node.values():
                if isinstance(val, (Mapping, list, tuple)):
                    _walk(val, depth + 1)
        elif isinstance(node, (list, tuple)):
            for item in node[:50]:
                _walk(item, depth + 1)

    _walk(data)
    return refs


def _safe_json_bytes(value: Any) -> tuple[str, int]:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text, len(text.encode("utf-8"))


def compact_worker_tool_payload(
    value: Any, *, max_text_chars: int = DEFAULT_WORKER_TEXT_CHAR_CAP
) -> Any:
    """Trim verbose prose fields before feeding into a worker LLM while keeping all IDs intact."""

    def _walk(node: Any, depth: int = 0) -> Any:
        if depth > 5:
            return node
        if isinstance(node, Mapping):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if (
                    isinstance(v, str)
                    and k in _COMPACTABLE_TEXT_KEYS
                    and len(v) > max_text_chars
                ):
                    out[k] = v[:max_text_chars].rstrip() + "… [compacted]"
                else:
                    out[k] = _walk(v, depth + 1)
            return out
        if isinstance(node, list):
            return [_walk(item, depth + 1) for item in node[:20]]
        if isinstance(node, tuple):
            return [_walk(item, depth + 1) for item in node[:20]]
        return node

    return _walk(value)


def _pairwise_max_overlap(prompts: Sequence[str]) -> float:
    """Return the maximum Jaccard term overlap across any pair of subtask prompts."""
    if len(prompts) < 2:
        return 0.0
    term_sets = [set(search_terms(p)) for p in prompts]
    max_overlap = 0.0
    for i in range(len(term_sets)):
        for j in range(i + 1, len(term_sets)):
            a, b = term_sets[i], term_sets[j]
            if not a or not b:
                continue
            union = len(a | b)
            if union > 0:
                max_overlap = max(max_overlap, len(a & b) / union)
    return round(max_overlap, 4)


class ResearchSubagentOrchestrator:
    """Executes parallel, context-isolated read-only research workers for one delegation."""

    def __init__(
        self,
        *,
        parent_tools: Mapping[str, ToolDefinition],
        model_call: WorkerModelCallable,
        tool_executor: WorkerToolExecutor,
        parent_budget_micro_usd: int = DEFAULT_PARENT_DELEGATION_BUDGET_MICRO_USD,
        max_steps_per_worker: int = 3,
        per_worker_timeout_seconds: float = DEFAULT_PER_WORKER_TIMEOUT_SECONDS,
        worker_text_char_cap: int = DEFAULT_WORKER_TEXT_CHAR_CAP,
        cancel_event: asyncio.Event | None = None,
        on_tool_result: WorkerToolResultCallback | None = None,
    ) -> None:
        self._parent_tools = {
            name: defn
            for name, defn in parent_tools.items()
            if defn.effect is ToolEffect.READ and name != DELEGATE_RESEARCH_SUBTASKS
        }
        self._model_call = model_call
        self._tool_executor = tool_executor
        self._parent_budget_micro_usd = parent_budget_micro_usd
        self._max_steps_per_worker = max(1, min(int(max_steps_per_worker), 6))
        self._per_worker_timeout_seconds = max(0.05, float(per_worker_timeout_seconds))
        self._worker_text_char_cap = max(200, int(worker_text_char_cap))
        self._external_cancel = cancel_event
        self._on_tool_result = on_tool_result
        self._templates = build_research_subagent_templates(
            self._parent_tools,
            max_steps=self._max_steps_per_worker,
        )

    async def execute(self, arguments: Mapping[str, Any]) -> ToolResult:
        raw_subtasks = arguments.get("subtasks")
        if not isinstance(raw_subtasks, list) or not raw_subtasks:
            return ToolResult.failure(
                "INVALID_SUBTASKS",
                "subtasks must be a non-empty list of 1 to 3 read-only tasks.",
            )
        if len(raw_subtasks) > MAX_RESEARCH_SUBTASKS_PER_CALL:
            return ToolResult.failure(
                "TOO_MANY_SUBTASKS",
                f"At most {MAX_RESEARCH_SUBTASKS_PER_CALL} parallel subtasks are allowed per call.",
            )

        parsed_tasks: list[tuple[str, str]] = []
        seen_task_keys: set[tuple[str, str]] = set()
        deduplicated_subtasks = 0
        valid_roles = {tmpl.template_id for tmpl in self._templates}
        for item in raw_subtasks:
            if not isinstance(item, Mapping):
                return ToolResult.failure("INVALID_SUBTASKS", "Each subtask must be an object.")
            role = str(item.get("role") or "").strip()
            objective = str(item.get("objective") or "").strip()
            scope_hint = str(item.get("scope_hint") or "").strip()
            if role not in valid_roles:
                return ToolResult.failure(
                    "INVALID_SUBAGENT_ROLE",
                    f"Unknown subagent role '{role}'. Allowed: {', '.join(sorted(valid_roles))}.",
                )
            if len(objective) < 5:
                return ToolResult.failure(
                    "INVALID_SUBTASKS", "Each subtask objective must be at least 5 characters."
                )
            scoped_prompt = f"{objective}\nScope: {scope_hint}" if scope_hint else objective
            norm_key = (role, " ".join(scoped_prompt.casefold().split()))
            if norm_key in seen_task_keys:
                deduplicated_subtasks += 1
                continue
            seen_task_keys.add(norm_key)
            parsed_tasks.append((role, scoped_prompt))

        subtask_overlap_ratio = _pairwise_max_overlap([prompt for _, prompt in parsed_tasks])
        worker_traces: dict[int, dict[str, Any]] = {}
        # Single-flight read-only tool cache shared across sibling workers within this
        # delegation. Prevents duplicate MCP/DB calls without leaking worker contexts.
        tool_cache: dict[str, asyncio.Future[ToolResult]] = {}
        tool_stats = {"total_calls": 0, "unique_calls": 0, "duplicates_prevented": 0}

        async def _cached_tool_exec(
            tool_name: str, tool_args: dict[str, Any], call_id: str
        ) -> ToolResult:
            tool_stats["total_calls"] += 1
            cache_key = canonical_json_hash({"tool": tool_name, "arguments": tool_args})
            existing_future = tool_cache.get(cache_key)
            if existing_future is not None:
                tool_stats["duplicates_prevented"] += 1
                return await asyncio.shield(existing_future)
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[ToolResult] = loop.create_future()
            tool_cache[cache_key] = fut
            tool_stats["unique_calls"] += 1
            try:
                res = await self._tool_executor(tool_name, tool_args, call_id)
                if self._on_tool_result is not None and res.status is ToolResultStatus.SUCCESS:
                    try:
                        await self._on_tool_result(tool_name, tool_args, call_id, res)
                    except Exception:
                        logger.warning(
                            "subagent_tool_result_callback_failed tool=%s",
                            tool_name,
                            exc_info=True,
                        )
                if not fut.done():
                    fut.set_result(res)
                return res
            except Exception as exc:
                tool_cache.pop(cache_key, None)
                if not fut.done():
                    fut.set_exception(exc)
                raise

        async def _run_isolated_worker(
            template: SubagentTemplate,
            task_prompt: str,
            cancel_event: asyncio.Event,
            slot: int,
        ) -> tuple[str, int]:
            # STRICT CONTEXT ISOLATION: brand-new conversation containing ONLY the
            # worker's system prompt and its scoped objective.
            messages: list[ModelMessage] = [
                ModelMessage(role="system", content=template.system_prompt),
                ModelMessage(role="user", content=task_prompt),
            ]
            allowed_defs = [
                self._parent_tools[name]
                for name in template.allowed_tools
                if name in self._parent_tools
            ]
            model_tools = tuple(
                ModelToolDefinition(
                    name=defn.identity,
                    description=defn.description,
                    parameters=defn.input_schema,
                )
                for defn in allowed_defs
            )
            allowed_set = {defn.identity for defn in allowed_defs}

            steps = 0
            tool_calls_used: list[str] = []
            evidence_refs: list[str] = []
            seen_refs: set[str] = set()
            raw_bytes = 0
            compacted_bytes = 0
            total_cost_micro_usd = 0
            final_text = ""

            async def _loop() -> str:
                nonlocal steps, raw_bytes, compacted_bytes, total_cost_micro_usd, final_text
                while steps < template.max_steps:
                    if cancel_event.is_set() or (
                        self._external_cancel is not None and self._external_cancel.is_set()
                    ):
                        raise asyncio.CancelledError("Subagent run cancelled")
                    steps += 1
                    response = await self._model_call(
                        ModelRequest(messages=tuple(messages), tools=model_tools)
                    )
                    cost_est = getattr(response, "cost_estimate", None)
                    cost_usd = float(getattr(cost_est, "amount", 0.0) or 0.0)
                    total_cost_micro_usd += max(0, int(round(cost_usd * 1_000_000)))

                    if not response.tool_calls:
                        final_text = (response.content or "").strip()
                        return final_text

                    messages.append(
                        ModelMessage(
                            role="assistant",
                            content=response.content or "",
                            tool_calls=response.tool_calls,
                        )
                    )
                    for call in response.tool_calls:
                        if cancel_event.is_set():
                            raise asyncio.CancelledError("Subagent run cancelled")
                        tool_name = call.name
                        call_id = call.provider_tool_call_id or f"subcall-{uuid4().hex[:8]}"
                        if tool_name not in allowed_set:
                            tool_payload = {
                                "error": "TOOL_NOT_ALLOWED_IN_SUBAGENT",
                                "message": f"Tool '{tool_name}' is not permitted for this worker.",
                            }
                            serialized, _ = _safe_json_bytes(tool_payload)
                            messages.append(
                                ModelMessage(
                                    role="tool",
                                    content=serialized,
                                    tool_call_id=call_id,
                                    name=tool_name,
                                )
                            )
                            continue
                        tool_calls_used.append(tool_name)
                        result = await _cached_tool_exec(tool_name, dict(call.arguments), call_id)
                        if result.status is ToolResultStatus.SUCCESS:
                            payload_obj = result.data
                            for ref in _extract_evidence_refs(payload_obj):
                                if ref not in seen_refs:
                                    seen_refs.add(ref)
                                    evidence_refs.append(ref)
                        else:
                            payload_obj = {
                                "error": result.error_code or "TOOL_ERROR",
                                "message": result.safe_message or "Tool execution failed.",
                            }
                        _, raw_nbytes = _safe_json_bytes(payload_obj)
                        raw_bytes += raw_nbytes
                        compacted_obj = compact_worker_tool_payload(
                            payload_obj, max_text_chars=self._worker_text_char_cap
                        )
                        serialized, compact_nbytes = _safe_json_bytes(compacted_obj)
                        compacted_bytes += compact_nbytes
                        messages.append(
                            ModelMessage(
                                role="tool",
                                content=serialized,
                                tool_call_id=call_id,
                                name=tool_name,
                            )
                        )

                if not final_text:
                    response = await self._model_call(
                        ModelRequest(
                            messages=tuple(
                                [
                                    *messages,
                                    ModelMessage(
                                        role="user",
                                        content=(
                                            "Step limit reached. Provide a concise final "
                                            "summary of verified findings and evidence IDs now."
                                        ),
                                    ),
                                ]
                            ),
                            tools=(),
                        )
                    )
                    cost_est = getattr(response, "cost_estimate", None)
                    cost_usd = float(getattr(cost_est, "amount", 0.0) or 0.0)
                    total_cost_micro_usd += max(0, int(round(cost_usd * 1_000_000)))
                    final_text = (response.content or "").strip()
                return final_text

            try:
                text = await asyncio.wait_for(_loop(), timeout=self._per_worker_timeout_seconds)
            except TimeoutError:
                worker_traces[slot] = {
                    "steps": steps,
                    "tool_calls": tuple(tool_calls_used),
                    "evidence_refs": tuple(evidence_refs),
                    "raw_tool_output_bytes": raw_bytes,
                    "worker_prompt_tool_bytes": compacted_bytes,
                    "timed_out": True,
                }
                raise TimeoutError(
                    f"Worker exceeded {self._per_worker_timeout_seconds}s timeout."
                ) from None

            worker_traces[slot] = {
                "steps": steps,
                "tool_calls": tuple(tool_calls_used),
                "evidence_refs": tuple(evidence_refs),
                "raw_tool_output_bytes": raw_bytes,
                "worker_prompt_tool_bytes": compacted_bytes,
                "timed_out": False,
            }
            return text, total_cost_micro_usd

        # Bind each slot to its own runner wrapper so concurrent workers record cleanly.
        slot_counter = {"next": 0}

        async def _dispatch_runner(
            template: SubagentTemplate, task: str, cancel_event: asyncio.Event
        ) -> tuple[str, int]:
            slot = slot_counter["next"]
            slot_counter["next"] += 1
            return await _run_isolated_worker(template, task, cancel_event, slot)

        manager = SubagentManager(
            templates=self._templates,
            tool_catalog=self._parent_tools,
            runner=_dispatch_runner,
            parent_budget_micro_usd=self._parent_budget_micro_usd,
            current_depth=0,
            max_concurrent=MAX_RESEARCH_SUBTASKS_PER_CALL,
        )

        tasks = [
            manager.spawn(template_id=role, task=scoped_prompt)
            for role, scoped_prompt in parsed_tasks
        ]
        cancel_bridge: asyncio.Task[None] | None = None
        if self._external_cancel is not None:
            async def _bridge_external_cancel() -> None:
                await self._external_cancel.wait()  # type: ignore[union-attr]
                await manager.cancel_all()

            cancel_bridge = asyncio.create_task(_bridge_external_cancel())
        try:
            results = await asyncio.gather(*tasks)
        finally:
            if cancel_bridge is not None and not cancel_bridge.done():
                cancel_bridge.cancel()

        rendered_results: list[dict[str, Any]] = []
        total_raw_bytes = 0
        total_worker_prompt_bytes = 0
        total_summary_bytes = 0
        total_cost = 0
        succeeded = 0
        all_evidence: list[str] = []
        seen_all_evidence: set[str] = set()

        for idx, (res, (_role, objective)) in enumerate(zip(results, parsed_tasks, strict=True)):
            meta = worker_traces.get(idx, {})
            summary_bytes = len((res.summary or "").encode("utf-8"))
            raw_bytes = int(meta.get("raw_tool_output_bytes", 0))
            prompt_bytes = int(meta.get("worker_prompt_tool_bytes", raw_bytes))
            total_raw_bytes += raw_bytes
            total_worker_prompt_bytes += prompt_bytes
            total_summary_bytes += summary_bytes
            total_cost += res.cost_micro_usd
            if res.status == "SUCCEEDED":
                succeeded += 1
            refs = list(meta.get("evidence_refs", ()))
            for ref in refs:
                if ref not in seen_all_evidence:
                    seen_all_evidence.add(ref)
                    all_evidence.append(ref)
            rendered_results.append(
                {
                    "subagent_id": res.subagent_id,
                    "template_id": res.template_id,
                    "objective": objective,
                    "status": res.status,
                    "summary": res.summary,
                    "steps": int(meta.get("steps", 0)),
                    "tool_calls": list(meta.get("tool_calls", ())),
                    "evidence_refs": refs,
                    "raw_tool_output_bytes": raw_bytes,
                    "returned_summary_bytes": summary_bytes,
                    "cost_micro_usd": res.cost_micro_usd,
                    "context_isolated": True,
                    "offloaded_artifact_ref": res.offloaded_artifact_ref,
                }
            )

        reduction_ratio = (
            round(max(0.0, 1.0 - (total_summary_bytes / total_raw_bytes)), 4)
            if total_raw_bytes > 0
            else 0.0
        )
        total_tool_calls = tool_stats["total_calls"]
        dup_prevented = tool_stats["duplicates_prevented"]
        dup_rate = round(dup_prevented / total_tool_calls, 4) if total_tool_calls > 0 else 0.0
        timed_out_count = sum(1 for m in worker_traces.values() if m.get("timed_out"))
        return ToolResult.success(
            {
                "subagent_results": rendered_results,
                "evidence_refs": all_evidence,
                "orchestration_metrics": {
                    "worker_count": len(rendered_results),
                    "succeeded_count": succeeded,
                    "failed_count": len(rendered_results) - succeeded,
                    "timed_out_count": timed_out_count,
                    "parallel_fanout": len(rendered_results) > 1,
                    "max_depth": MAX_SUBAGENT_DEPTH,
                    "write_tools_blocked": True,
                    "context_isolated": True,
                    "deduplicated_subtasks": deduplicated_subtasks,
                    "subtask_overlap_ratio": subtask_overlap_ratio,
                    "total_tool_calls": total_tool_calls,
                    "unique_tool_calls": tool_stats["unique_calls"],
                    "duplicate_tool_calls_prevented": dup_prevented,
                    "duplicate_tool_call_rate": dup_rate,
                    "total_raw_tool_output_bytes": total_raw_bytes,
                    "total_worker_prompt_tool_bytes": total_worker_prompt_bytes,
                    "total_returned_summary_bytes": total_summary_bytes,
                    "context_reduction_ratio": reduction_ratio,
                    "total_cost_micro_usd": total_cost,
                },
            }
        )


__all__ = [
    "DELEGATE_RESEARCH_SUBTASKS",
    "DEFAULT_PARENT_DELEGATION_BUDGET_MICRO_USD",
    "DEFAULT_SUBAGENT_BUDGET_MICRO_USD",
    "MAX_RESEARCH_SUBTASKS_PER_CALL",
    "ROLE_CITATION_VERIFIER",
    "ROLE_PAPER_DISCOVERY",
    "ROLE_PAPER_READER",
    "ResearchSubagentOrchestrator",
    "WorkerExecutionTrace",
    "build_research_subagent_templates",
    "delegate_research_subtasks_definition",
    "has_research_read_tools",
]
