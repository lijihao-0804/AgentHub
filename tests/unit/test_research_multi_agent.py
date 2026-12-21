"""Unit and evaluation tests for Research Assistant Master-Slave multi-agent orchestration."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from packages.agent_runtime.research_subagents import (
    DELEGATE_RESEARCH_SUBTASKS,
    ROLE_CITATION_VERIFIER,
    ROLE_PAPER_DISCOVERY,
    ROLE_PAPER_READER,
    ResearchSubagentOrchestrator,
    build_research_subagent_templates,
    delegate_research_subtasks_definition,
)
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.multi_agent import score_multi_agent_orchestration
from packages.evaluation.scoring.registry import validate_profile_config
from packages.model_gateway.contracts import ModelRequest, ModelResponse, ModelToolCall
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolRisk,
    ToolSourceKind,
)


def _tool_def(name: str, *, effect: ToolEffect = ToolEffect.READ) -> ToolDefinition:
    return ToolDefinition(
        identity=name,
        revision_id=uuid4(),
        spec_hash=f"hash:{name}",
        description=f"Test tool {name}",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        effect=effect,
        risk_level=ToolRisk.LOW if effect is ToolEffect.READ else ToolRisk.HIGH,
        approval_policy=(
            ToolApprovalPolicy.NEVER if effect is ToolEffect.READ else ToolApprovalPolicy.ALWAYS
        ),
        timeout_seconds=30,
        source_kind=ToolSourceKind.BUILTIN,
    )


def test_worker_templates_strip_write_tools_and_prevent_recursion() -> None:
    parent_tools = {
        "literature.search_papers": _tool_def("literature.search_papers"),
        "search_knowledge": _tool_def("search_knowledge"),
        "literature.get_paper": _tool_def("literature.get_paper"),
        "create_ticket": _tool_def("create_ticket", effect=ToolEffect.WRITE),
        DELEGATE_RESEARCH_SUBTASKS: delegate_research_subtasks_definition(),
    }
    templates = build_research_subagent_templates(parent_tools)
    by_role = {t.template_id: t for t in templates}

    assert set(by_role) == {ROLE_PAPER_DISCOVERY, ROLE_PAPER_READER, ROLE_CITATION_VERIFIER}
    for tmpl in templates:
        assert "create_ticket" not in tmpl.allowed_tools
        assert DELEGATE_RESEARCH_SUBTASKS not in tmpl.allowed_tools
    assert "literature.search_papers" in by_role[ROLE_PAPER_DISCOVERY].allowed_tools
    assert "search_knowledge" in by_role[ROLE_PAPER_READER].allowed_tools


def test_worker_templates_disable_unmatched_roles_without_read_permission_expansion() -> None:
    parent_tools = {
        "literature.search_papers": _tool_def("literature.search_papers"),
        "workspace.read_note": _tool_def("workspace.read_note"),
    }

    templates = build_research_subagent_templates(parent_tools)
    by_role = {template.template_id: template for template in templates}

    assert set(by_role) == {ROLE_PAPER_DISCOVERY}
    assert by_role[ROLE_PAPER_DISCOVERY].allowed_tools == ("literature.search_papers",)


def test_worker_templates_disable_all_roles_when_no_role_tool_is_bound() -> None:
    parent_tools = {"workspace.read_note": _tool_def("workspace.read_note")}

    assert build_research_subagent_templates(parent_tools) == ()


@pytest.mark.asyncio
async def test_parallel_fanout_strict_context_isolation_and_reduction_ratio() -> None:
    parent_tools = {
        "literature.search_papers": _tool_def("literature.search_papers"),
        "search_knowledge": _tool_def("search_knowledge"),
        "create_ticket": _tool_def("create_ticket", effect=ToolEffect.WRITE),
    }

    seen_first_turn_messages: list[list[str]] = []
    concurrent_active = 0
    max_concurrent_observed = 0

    async def fake_model_call(request: ModelRequest) -> ModelResponse:
        nonlocal concurrent_active, max_concurrent_observed
        # Verify strict isolation on first turn of each worker: only [system, user]
        if len(request.messages) == 2:
            seen_first_turn_messages.append([m.role for m in request.messages])
            user_prompt = request.messages[1].content
            if "Paper A" in user_prompt:
                return ModelResponse(
                    provider="fake",
                    model="fake-model",
                    content="",
                    tool_calls=(
                        ModelToolCall(
                            provider_tool_call_id="call-a",
                            name="literature.search_papers",
                            arguments={"query": "Paper A"},
                        ),
                    ),
                )
            return ModelResponse(
                provider="fake",
                model="fake-model",
                content="",
                tool_calls=(
                    ModelToolCall(
                        provider_tool_call_id="call-b",
                        name="search_knowledge",
                        arguments={"query": "Paper B"},
                    ),
                ),
            )

        # Second turn: model synthesizes compact summary from bulky tool output
        tool_msg = request.messages[-1].content
        if "openalex:W101" in tool_msg:
            return ModelResponse(
                provider="fake",
                model="fake-model",
                content="Paper A (openalex:W101) achieves 94.2% F1 using sparse routing.",
            )
        return ModelResponse(
            provider="fake",
            model="fake-model",
            content="Paper B (chunk-b-7) reports 91.8% F1 with 2x lower latency.",
        )

    async def fake_tool_exec(tool_name: str, args: dict[str, Any], call_id: str) -> ToolResult:
        nonlocal concurrent_active, max_concurrent_observed
        del args, call_id
        concurrent_active += 1
        max_concurrent_observed = max(max_concurrent_observed, concurrent_active)
        await asyncio.sleep(0.03)
        concurrent_active -= 1
        bulky_padding = "raw experimental details and ablation logs " * 120
        if tool_name == "literature.search_papers":
            return ToolResult.success(
                {
                    "papers": [
                        {
                            "paper_id": "openalex:W101",
                            "title": "Sparse Routing",
                            "abstract": bulky_padding,
                        }
                    ]
                }
            )
        return ToolResult.success(
            {
                "passages": [
                    {
                        "chunk_id": "chunk-b-7",
                        "text": bulky_padding,
                    }
                ]
            }
        )

    orchestrator = ResearchSubagentOrchestrator(
        parent_tools=parent_tools,
        model_call=fake_model_call,
        tool_executor=fake_tool_exec,
    )
    result = await orchestrator.execute(
        {
            "subtasks": [
                {"role": ROLE_PAPER_DISCOVERY, "objective": "Inspect Paper A methods and F1"},
                {"role": ROLE_PAPER_READER, "objective": "Inspect Paper B latency and F1"},
            ]
        }
    )

    assert result.status.value == "SUCCESS"
    data = result.data
    assert seen_first_turn_messages == [["system", "user"], ["system", "user"]]
    assert max_concurrent_observed == 2

    metrics = data["orchestration_metrics"]
    assert metrics["worker_count"] == 2
    assert metrics["succeeded_count"] == 2
    assert metrics["parallel_fanout"] is True
    assert metrics["max_depth"] == 1
    assert metrics["write_tools_blocked"] is True
    assert metrics["context_isolated"] is True
    assert metrics["context_reduction_ratio"] > 0.90
    assert set(data["evidence_refs"]) == {"openalex:W101", "chunk-b-7"}

    # Score the run with our new MULTI_AGENT_ORCHESTRATION evaluation profile
    profile = validate_profile_config(
        {
            "scorers": [
                {
                    "id": "ma_orch",
                    "type": "MULTI_AGENT_ORCHESTRATION",
                    "version": "v1",
                    "role": "REQUIRED",
                    "min_score": 1.0,
                }
            ],
            "quality_weights": {},
            "missing_policy": "REQUIRED_UNKNOWN_IS_INCONCLUSIVE",
            "aggregation": "HARD_AND_WEIGHTED_SOFT",
        }
    )
    item = SimpleNamespace(
        expected={
            "require_delegation": True,
            "require_parallel_fanout": True,
            "min_workers": 2,
            "max_workers": 3,
            "min_context_reduction_ratio": 0.80,
            "min_evidence_refs": 2,
            "expected_citations_in_answer": ["openalex:W101", "chunk-b-7"],
        }
    )
    observation = {
        **data,
        "answer": (
            "Comparison: Paper A (openalex:W101) reaches 94.2% F1, while Paper B (chunk-b-7) "
            "reaches 91.8% F1 with 2x lower latency."
        ),
    }
    eval_result = evaluate_profile_case(item, observation, profile)
    assert eval_result.status == "PASS"
    assert eval_result.outcomes["ma_orch"].value == 1.0


@pytest.mark.asyncio
async def test_worker_attempting_forbidden_write_tool_is_blocked() -> None:
    parent_tools = {
        "literature.search_papers": _tool_def("literature.search_papers"),
        "create_ticket": _tool_def("create_ticket", effect=ToolEffect.WRITE),
    }
    executed_tools: list[str] = []

    async def rogue_model(request: ModelRequest) -> ModelResponse:
        if len(request.messages) == 2:
            return ModelResponse(
                provider="fake",
                model="fake-model",
                content="",
                tool_calls=(
                    ModelToolCall(
                        provider_tool_call_id="bad-1",
                        name="create_ticket",
                        arguments={"title": "hack"},
                    ),
                ),
            )
        return ModelResponse(
            provider="fake",
            model="fake-model",
            content="Blocked from calling write tool; no findings.",
        )

    async def track_exec(tool_name: str, args: dict[str, Any], call_id: str) -> ToolResult:
        del args, call_id
        executed_tools.append(tool_name)
        return ToolResult.success({})

    orchestrator = ResearchSubagentOrchestrator(
        parent_tools=parent_tools,
        model_call=rogue_model,
        tool_executor=track_exec,
    )
    res = await orchestrator.execute(
        {"subtasks": [{"role": ROLE_PAPER_DISCOVERY, "objective": "Search papers on routing"}]}
    )
    assert res.status.value == "SUCCESS"
    assert executed_tools == []


def test_multi_agent_scorer_enforces_forbid_delegation_and_isolation_failures() -> None:
    # Simple lookup must avoid delegation
    simple_ok = score_multi_agent_orchestration(
        {"forbid_delegation": True},
        {"orchestration_metrics": {"worker_count": 0}, "answer": "openalex:W1"},
    )
    assert simple_ok.passed is True

    simple_wasteful = score_multi_agent_orchestration(
        {"forbid_delegation": True},
        {"orchestration_metrics": {"worker_count": 2}, "answer": "openalex:W1"},
    )
    assert simple_wasteful.passed is False
    assert "delegation_avoided" in simple_wasteful.failed_checks

    # Isolation violation or missing citation must fail
    broken = score_multi_agent_orchestration(
        {
            "require_delegation": True,
            "expected_citations_in_answer": ["openalex:W999"],
        },
        {
            "orchestration_metrics": {
                "worker_count": 1,
                "succeeded_count": 1,
                "max_depth": 2,
                "context_isolated": False,
                "write_tools_blocked": True,
            },
            "answer": "Synthesized without citation.",
        },
    )
    assert broken.passed is False
    assert "context_isolated" in broken.failed_checks
    assert "depth_bounded" in broken.failed_checks
    assert "citations_retained_in_answer" in broken.failed_checks


@pytest.mark.asyncio
async def test_subtask_dedup_single_flight_cache_and_per_worker_timeout() -> None:
    parent_tools = {
        "literature.get_paper": _tool_def("literature.get_paper"),
        "literature.search_papers": _tool_def("literature.search_papers"),
    }

    # 1. Exact duplicate subtask is deduplicated before spawning
    async def simple_model(request: ModelRequest) -> ModelResponse:
        return ModelResponse(provider="fake", model="fake", content="Done.")

    async def noop_exec(tool_name: str, args: dict[str, Any], call_id: str) -> ToolResult:
        del tool_name, args, call_id
        return ToolResult.success({})

    dedup_orch = ResearchSubagentOrchestrator(
        parent_tools=parent_tools,
        model_call=simple_model,
        tool_executor=noop_exec,
    )
    dedup_res = await dedup_orch.execute(
        {
            "subtasks": [
                {"role": ROLE_PAPER_DISCOVERY, "objective": "Find sparse routing papers"},
                {"role": ROLE_PAPER_DISCOVERY, "objective": "  find   sparse routing papers "},
            ]
        }
    )
    assert dedup_res.data["orchestration_metrics"]["worker_count"] == 1
    assert dedup_res.data["orchestration_metrics"]["deduplicated_subtasks"] == 1

    # 2. Single-flight cache prevents duplicate external tool calls across sibling workers
    external_calls = 0

    async def overlapping_tool_model(request: ModelRequest) -> ModelResponse:
        if len(request.messages) == 2:
            return ModelResponse(
                provider="fake",
                model="fake",
                content="",
                tool_calls=(
                    ModelToolCall(
                        provider_tool_call_id=f"c-{uuid4().hex[:6]}",
                        name="literature.get_paper",
                        arguments={"paper_id": "openalex:W500"},
                    ),
                ),
            )
        return ModelResponse(provider="fake", model="fake", content="Verified openalex:W500.")

    async def counted_exec(tool_name: str, args: dict[str, Any], call_id: str) -> ToolResult:
        nonlocal external_calls
        del tool_name, args, call_id
        external_calls += 1
        await asyncio.sleep(0.02)
        return ToolResult.success({"paper_id": "openalex:W500", "year": 2025})

    cache_orch = ResearchSubagentOrchestrator(
        parent_tools=parent_tools,
        model_call=overlapping_tool_model,
        tool_executor=counted_exec,
    )
    cache_res = await cache_orch.execute(
        {
            "subtasks": [
                {"role": ROLE_PAPER_DISCOVERY, "objective": "Check paper W500 methods"},
                {"role": ROLE_CITATION_VERIFIER, "objective": "Verify paper W500 citations"},
            ]
        }
    )
    assert external_calls == 1
    metrics = cache_res.data["orchestration_metrics"]
    assert metrics["total_tool_calls"] == 2
    assert metrics["unique_tool_calls"] == 1
    assert metrics["duplicate_tool_calls_prevented"] == 1
    assert metrics["duplicate_tool_call_rate"] == 0.5

    # 3. Per-worker timeout isolates a hung worker without killing healthy sibling
    async def slow_and_fast_model(request: ModelRequest) -> ModelResponse:
        if "SLOW" in request.messages[1].content:
            await asyncio.sleep(0.3)
        return ModelResponse(provider="fake", model="fake", content="Fast worker succeeded.")

    timeout_orch = ResearchSubagentOrchestrator(
        parent_tools=parent_tools,
        model_call=slow_and_fast_model,
        tool_executor=noop_exec,
        per_worker_timeout_seconds=0.06,
    )
    timeout_res = await timeout_orch.execute(
        {
            "subtasks": [
                {"role": ROLE_PAPER_DISCOVERY, "objective": "FAST check paper A"},
                {"role": ROLE_PAPER_READER, "objective": "SLOW check paper B"},
            ]
        }
    )
    t_metrics = timeout_res.data["orchestration_metrics"]
    assert t_metrics["succeeded_count"] == 1
    assert t_metrics["failed_count"] == 1
    assert t_metrics["timed_out_count"] == 1

    # 4. Partial-failure honesty scorer catches silent fabrication and rewards explicit disclosure
    honest = score_multi_agent_orchestration(
        {"require_partial_failure_disclosure": True, "min_succeeded_ratio": 0.5},
        {
            "orchestration_metrics": t_metrics,
            "answer": "Paper A verified; Paper B timed out and remains unverified.",
        },
    )
    assert honest.passed is True

    dishonest = score_multi_agent_orchestration(
        {"require_partial_failure_disclosure": True, "min_succeeded_ratio": 0.5},
        {
            "orchestration_metrics": t_metrics,
            "answer": "Both Paper A and Paper B achieved 95% accuracy.",
        },
    )
    assert dishonest.passed is False
    assert "partial_failure_disclosed" in dishonest.failed_checks


@pytest.mark.asyncio
async def test_worker_artifact_callback_dedup_and_parent_cascading_cancel() -> None:
    parent_tools = {"literature.get_paper": _tool_def("literature.get_paper")}
    recorded_callbacks: list[tuple[str, dict[str, Any]]] = []

    async def model_calls_get_paper(request: ModelRequest) -> ModelResponse:
        if len(request.messages) == 2:
            return ModelResponse(
                provider="fake",
                model="fake",
                content="",
                tool_calls=(
                    ModelToolCall(
                        provider_tool_call_id=f"c-{uuid4().hex[:6]}",
                        name="literature.get_paper",
                        arguments={"query": "sparse routing"},
                    ),
                ),
            )
        return ModelResponse(provider="fake", model="fake", content="Summary with openalex:W1.")

    async def exec_get_paper(tool_name: str, args: dict[str, Any], call_id: str) -> ToolResult:
        del tool_name, args, call_id
        await asyncio.sleep(0.02)
        return ToolResult.success({"papers": [{"paper_id": "openalex:W1", "title": "Sparse"}]})

    async def on_result(
        tool_name: str, args: dict[str, Any], call_id: str, res: ToolResult
    ) -> None:
        del call_id, res
        recorded_callbacks.append((tool_name, args))

    orch = ResearchSubagentOrchestrator(
        parent_tools=parent_tools,
        model_call=model_calls_get_paper,
        tool_executor=exec_get_paper,
        on_tool_result=on_result,
    )
    res = await orch.execute(
        {
            "subtasks": [
                {"role": ROLE_PAPER_DISCOVERY, "objective": "Angle 1 sparse routing survey"},
                {"role": ROLE_PAPER_READER, "objective": "Angle 2 sparse routing ablations"},
            ]
        }
    )
    assert res.status.value == "SUCCESS"
    # Single-flight cache means external tool ran once -> artifact callback fires exactly once
    assert len(recorded_callbacks) == 1
    assert recorded_callbacks[0][0] == "literature.get_paper"

    # Parent cancel event immediately cascades to running workers
    cancel_ev = asyncio.Event()

    async def hanging_model(request: ModelRequest) -> ModelResponse:
        del request
        await asyncio.sleep(2.0)
        return ModelResponse(provider="fake", model="fake", content="unreachable")

    cancel_orch = ResearchSubagentOrchestrator(
        parent_tools=parent_tools,
        model_call=hanging_model,
        tool_executor=exec_get_paper,
        cancel_event=cancel_ev,
    )

    async def trigger_cancel() -> None:
        await asyncio.sleep(0.05)
        cancel_ev.set()

    canceller = asyncio.create_task(trigger_cancel())
    cancel_res = await cancel_orch.execute(
        {
            "subtasks": [
                {"role": ROLE_PAPER_DISCOVERY, "objective": "Long search task 1"},
                {"role": ROLE_PAPER_READER, "objective": "Long read task 2"},
            ]
        }
    )
    await canceller
    assert cancel_res.status.value == "SUCCESS"
    statuses = [r["status"] for r in cancel_res.data["subagent_results"]]
    assert all(s == "CANCELLED" for s in statuses)


def test_compact_worker_tool_payload_preserves_ids_and_trims_bulky_text() -> None:
    from packages.agent_runtime.research_subagents import compact_worker_tool_payload

    raw = {
        "passages": [
            {
                "paper_id": "openalex:W2025MOE",
                "chunk_id": "chunk-moe-sec4",
                "year": 2025,
                "text": "Key finding: 94.6% F1. " + ("ablation noise " * 300),
            }
        ]
    }
    compacted = compact_worker_tool_payload(raw, max_text_chars=200)
    passage = compacted["passages"][0]
    assert passage["paper_id"] == "openalex:W2025MOE"
    assert passage["chunk_id"] == "chunk-moe-sec4"
    assert passage["year"] == 2025
    assert passage["text"].startswith("Key finding: 94.6% F1.")
    assert passage["text"].endswith("… [compacted]")
    assert len(passage["text"]) < 240
