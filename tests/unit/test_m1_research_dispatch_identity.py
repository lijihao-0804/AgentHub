"""M1: the next catalog cannot change a completed delegation's provenance."""

from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.adapters.langgraph.runtime import compile_agent_graph
from packages.agent_runtime.deferred_tools import SEARCH_TOOLS, partition_catalog, search_catalog
from packages.agent_runtime.research_subagents import (
    DELEGATE_RESEARCH_SUBTASKS as DELEGATE,
)
from packages.agent_runtime.research_subagents import (
    delegate_research_subtasks_definition,
)
from packages.agent_runtime.runtime_domains import ResearchPolicy
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.tools.contracts import ToolEffect, ToolResult, ToolSourceKind
from tests.unit.test_research_multi_agent import _tool_def
from tests.unit.test_research_reentry import checkpoint
from tests.unit.test_research_runtime import ARGS, harness
from tests.unit.test_runtime_rag_evidence_projection import _model_graph

pytestmark = pytest.mark.asyncio


def setup_round(query, ledger):
    child, state, send, budget = harness()
    graph = _model_graph(request_sink=[])
    graph.run, graph.service, graph.context = child.run, child.service, child.context
    if not ledger:
        graph.service.model_attempt_budget_factory = None
    store = checkpoint(graph, state)
    state["runtime"].update(
        query_rewrite="paper_comparison_v2", max_parallel_reads=2, deferred_tool_threshold=1
    )
    tools = {
        name: replace(_tool_def(name), source_kind=ToolSourceKind.MCP)
        for name in ("get_paper", "get_ticket")
    }
    state["tool_definitions"], state["deferred_tools"] = partition_catalog(tools, state["runtime"])
    _, update = search_catalog(state, {"query": "get_paper"})
    state.update(update)
    ResearchPolicy.register(state["spec"], state["tool_definitions"])
    assert DELEGATE in state["tool_definitions"]
    calls = [
        {"name": DELEGATE, "arguments": ARGS, "tool_call_id": "worker"},
        {"name": SEARCH_TOOLS, "arguments": {"query": query}, "tool_call_id": "search"},
    ]
    state.update(messages=[], proposed_tool_calls=calls, pending_tool_calls=calls)
    return graph, state, send, budget, store


@pytest.mark.parametrize("ledger", [False, True])
@pytest.mark.parametrize("query", ["get_paper", "get_ticket"])
async def test_timeout_survives_catalog_rotation(query, ledger):
    graph, state, send, budget, store = setup_round(query, ledger)
    send.side_effect = TimeoutError()
    parent = AsyncMock(return_value={"final_output": "done"})
    flow = compile_agent_graph(
        AgentRunState,
        nodes={
            "read_execute": graph.read_execute,
            "observation": graph.observation,
            "model": parent,
            "finish": graph.finish,
        },
        edges=(
            ("__START__", "read_execute"),
            ("read_execute", "observation"),
            ("model", "finish"),
            ("finish", "__END__"),
        ),
        conditional_edges={"observation": graph.after_observation},
    )
    result = await flow.ainvoke(state)
    assert (DELEGATE in result["tool_definitions"]) == (query == "get_paper")
    send.assert_awaited_once()
    assert budget.reserve_attempt.await_count == int(ledger)
    parent.assert_not_awaited()
    assert result["failure_code"] == "UNKNOWN_OUTCOME"
    assert result["run_status"] == graph.pending_finish["status"] == "NEEDS_ATTENTION"
    (child,) = store["results"].values()
    assert child["trace"]["unknown"] is True
    (receipt,) = child["receipts"]
    assert receipt["dispatch_uncertain"] is True
    assert receipt["attempt_status"] == "UNKNOWN"
    assert result["usage_records"][0]["child_receipt"] == receipt["child_receipt"]


@pytest.mark.parametrize(
    "change",
    [
        {"source_kind": ToolSourceKind.MCP},
        {"revision_id": uuid4()},
        {"spec_hash": "foreign"},
        {"identity": "other"},
        {"effect": ToolEffect.WRITE},
    ],
)
async def test_same_name_cannot_acquire_delegation_privileges(change):
    graph, state, send, _, store = setup_round("get_paper", False)
    fake = replace(delegate_research_subtasks_definition(), **change)
    state["tool_definitions"][DELEGATE] = fake
    ResearchPolicy.register(state["spec"], state["tool_definitions"])
    assert state["tool_definitions"][DELEGATE] is fake
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.failure("UNKNOWN_OUTCOME", "foreign")
    )
    state.update(await graph.read_execute(dict(state)))
    graph._execute_published_read.assert_awaited_once()
    send.assert_not_awaited()
    assert not store
    state["tool_definitions"][DELEGATE] = delegate_research_subtasks_definition()
    observed = await graph.observation(state)
    assert observed["failure_code"] is None
    assert "run_status" not in observed


async def test_successful_evidence_survives_catalog_removal():
    from tests.unit.test_research_parent_evidence import _registered

    graph, state, _, _, _ = setup_round("get_ticket", False)
    registered, output = _registered(graph)
    state["messages"] = registered["messages"][:3]

    async def delegate(local_state, arguments):
        local_state["rag_evidence_registry"] = registered["rag_evidence_registry"]
        return ToolResult.success(output)

    graph._execute_research_subagents = delegate
    state.update(await graph.read_execute(dict(state)))
    assert DELEGATE not in state["tool_definitions"]
    observed = await graph.observation(state)
    assert "research_evidence" in observed["messages"][-2].content
    assert observed["rag_evidence_registry"] == registered["rag_evidence_registry"]
