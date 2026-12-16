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
