"""M2: production proposal, policy, Worker gateway, cache and read dispatch."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from packages.agent_runtime.adapters.langgraph import checkpoint_config, compile_agent_graph
from packages.agent_runtime.research_subagents import DELEGATE_RESEARCH_SUBTASKS
from packages.agent_runtime.runtime_domains import ResearchPolicy
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolResult, ToolSourceKind
from tests.unit.test_research_multi_agent import _tool_def
from tests.unit.test_research_reentry import checkpoint
from tests.unit.test_research_runtime import RESPONSE, TASK, harness
from tests.unit.test_runtime_rag_evidence_projection import _model_graph

pytestmark = pytest.mark.asyncio
TOOL = "remote.get_paper"
DELEGATE = ModelToolCall(
    DELEGATE_RESEARCH_SUBTASKS,
    {"subtasks": [TASK, dict(TASK, objective="Verify the second paper")]},
    "coordinator",
)


def read(query):
    return ModelToolCall(TOOL, {"query": query}, query)


class Handler:
    def __init__(self):
        self.calls = []
        self.active = self.peak = 0

    async def execute(self, *, arguments, **kwargs):
        self.calls.append(arguments["query"])
        self.active += 1
        self.peak = max(self.active, self.peak)
        try:
            await asyncio.sleep(0.01)
            return ToolResult.success({"title": "synthetic"})
        finally:
            self.active -= 1


def setup(limit, slots, *, shared=False):
    child, state, send, _ = harness()
    graph = _model_graph(request_sink=[])
    graph.run, graph.service, graph.context = child.run, child.service, child.context
    graph.run.agent_version_id = uuid4()
    gateway = graph.service.model_gateway_factory(None)
    _, credentials = gateway._prepare_frozen_execution.return_value
    for credential in credentials.values():
        credential.id = uuid4()
        credential.base_url = None
    handler = graph.service.tool_runtime = Handler()
    state["runtime"].pop("max_cost_micro_usd")
    state["runtime"].update(
        max_tool_calls=limit,
        max_parallel_reads=slots,
        max_identical_calls=4,
        research_subagents={"enabled": True},
    )
    state["tool_definitions"] = {TOOL: replace(_tool_def(TOOL), source_kind=ToolSourceKind.MCP)}
    ResearchPolicy.register(state["spec"], state["tool_definitions"])
    state.update(model_round_count=1, messages=[])
    proposals = []

    async def respond(profile, credential, request):
        if request.messages[-1].role == "tool":
            return RESPONSE
        slot = len(proposals)
        queries = ["common"] * 3 if shared else [f"{slot}-{i}" for i in range(3)]
        proposals.append(queries)
        return replace(RESPONSE, tool_calls=tuple(read(query) for query in queries))

    send.side_effect = respond
    return graph, state, handler, proposals


async def batch(graph, state, *calls):
    state["model_response"] = replace(RESPONSE, tool_calls=calls)
    state.update(await graph.tool_proposal(state))
    assert not state.get("failure_code")
    state.update(await graph.policy(state))
    return await asyncio.wait_for(graph.read_execute(dict(state)), 3)


@pytest.mark.parametrize(
    "limit,slots,parent",
    [(1, 1, False), (3, 1, False), (4, 2, False), (3, 1, True), (4, 2, True), (7, 2, True)],
)
async def test_two_workers_share_run_allowance_and_slots(limit, slots, parent):
    graph, state, handler, proposals = setup(limit, slots)
    calls = (DELEGATE, read("parent")) if parent else (DELEGATE,)
    update = await batch(graph, state, *calls)
    assert state["tool_call_count"] == len(calls)
    result = update["executed_observations"]["coordinator"]
    assert result.data["orchestration_metrics"]["total_tool_calls"] == 6
    assert len(proposals) == 2 and len(set(proposals[0] + proposals[1])) == 6
    assert len(handler.calls) == update["physical_read_count"] == limit
    assert handler.peak == slots and handler.active == 0
    assert ("parent" in handler.calls) == parent


async def test_cached_sibling_and_completed_child_replay_leave_one_real_read():
    graph, state, handler, _ = setup(2, 1, shared=True)
    state["runtime"]["max_cost_micro_usd"] = 200000
    store = checkpoint(graph, state)
    update = await batch(graph, state, DELEGATE)
    metrics = update["executed_observations"]["coordinator"].data["orchestration_metrics"]
    assert metrics["total_tool_calls"] == 6
    assert metrics["duplicate_tool_calls_prevented"] == 5
    assert handler.calls == ["common"]
    assert update["physical_read_count"] == store["physical_read_count"] == 1

    # Discard the node return value and process state. Only child receipts survived.
    resumed = _model_graph(request_sink=[])
    resumed.run, resumed.service, resumed.context = graph.run, graph.service, graph.context
    resumed._checkpoint_active = True
    resumed.execution_owner_token = None
    replay = await resumed.read_execute({**state, "usage_records": []})
    assert handler.calls == ["common"]
    assert replay["physical_read_count"] == 1
    state.update(replay, model_round_count=2)
    final = await batch(resumed, state, read("remaining"))
    assert final["physical_read_count"] == 2 and handler.calls == ["common", "remaining"]


async def test_graph_checkpoint_carries_worker_debits_into_fresh_parent():
    graph, state, handler, _ = setup(7, 2)
    state["model_response"] = replace(RESPONSE, tool_calls=(DELEGATE,))
    state.update(await graph.tool_proposal(state))
    state.update(await graph.policy(state))
    saver = InMemorySaver()
    config = checkpoint_config(graph.run.workspace_id, graph.run.id)

    async def execute(checkpoint):
        # The offline gateway's synthetic plan is not a serializable frozen spec.
        return await graph.read_execute({**state, **checkpoint})

    flow = compile_agent_graph(
        AgentRunState,
        nodes={"read_execute": execute},
        edges=[("__START__", "read_execute"), ("read_execute", "__END__")],
        conditional_edges={},
        checkpointer=saver,
    )
    await flow.ainvoke({"tool_call_count": state["tool_call_count"]}, config)
    saved = (await saver.aget_tuple(config)).checkpoint["channel_values"]
    assert saved["physical_read_count"] == 6
    resumed = _model_graph(request_sink=[])
    resumed.run, resumed.service, resumed.context = graph.run, graph.service, graph.context
    state.update(saved, model_round_count=2)
    second = await batch(resumed, state, read("last"), read("blocked"))
    assert state["tool_call_count"] == 3
    assert second["physical_read_count"] == len(handler.calls) == 7
    assert second["executed_observations"]["blocked"].error_code == "AGENT_MAX_TOOL_CALLS_EXCEEDED"


async def test_approved_read_and_auto_read_use_same_last_slot():
    graph, state, handler, _ = setup(1, 1)
    call = {"name": TOOL, "arguments": {"query": "approved"}, "tool_call_id": "id"}
    await graph._execute_published_read(state, call, approval_claim=(graph.run.id, uuid4()))
    update = await batch(graph, state, read("blocked"))
    assert update["physical_read_count"] == 1
    assert handler.calls == ["approved"]


async def test_cache_waiters_never_request_a_durable_reservation():
    graph, state, handler, _ = setup(2, 2, shared=True)
    graph.execution_owner_token = "owner"
    db = SimpleNamespace(
        get=AsyncMock(return_value=None),
        scalar=AsyncMock(side_effect=[1, 2]),
        commit=AsyncMock(),
    )
    graph.service.session_factory = lambda: nullcontext(db)
    first = await batch(graph, state, DELEGATE)
    assert handler.calls == ["common"]
    assert db.scalar.await_count == db.commit.await_count == 1
    state.update(first, model_round_count=2)
    await batch(graph, state, read("remaining"))
    assert db.scalar.await_count == db.commit.await_count == 2
    assert handler.calls == ["common", "remaining"]


async def test_failed_read_releases_slot_but_not_its_dispatch_charge():
    graph, state, handler, _ = setup(2, 1)
    handler.execute = AsyncMock(side_effect=[TimeoutError(), ToolResult.success({})])
    first = await batch(graph, state, read("timeout"), read("next"))
    assert first["physical_read_count"] == 2
    assert first["executed_observations"]["timeout"].error_code == "TOOL_EXECUTION_FAILED"
    assert first["executed_observations"]["next"].error_code is None
    # Re-enter the original node with its stale input on the same live graph.
    replay = await graph.read_execute(state)
    assert handler.execute.await_count == 2
    assert all(
        result.error_code == "AGENT_MAX_TOOL_CALLS_EXCEEDED"
        for result in replay["executed_observations"].values()
    )
