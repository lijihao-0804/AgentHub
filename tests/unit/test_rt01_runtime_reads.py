import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from packages.agent_runtime.runtime_domains import ResearchPolicy, RuntimeDomainPolicies
from packages.agent_runtime.tool_offload import read_tool_artifact_definition
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolResult
from tests.unit.test_ce02_context_overflow import _fixture


def _reads():
    fixture = _fixture()
    graph, state = fixture.graph, fixture.state
    graph.service = SimpleNamespace(artifact_recorder=None)
    state["tool_definitions"] = {"rows": replace(read_tool_artifact_definition(), identity="rows")}
    state["runtime"].update(max_parallel_reads=2, max_tool_calls=5, max_identical_calls=2)
    state["model_response"] = SimpleNamespace(
        tool_calls=tuple(
            ModelToolCall(name="rows", arguments={"i": i}, provider_tool_call_id=f"id{i}")
            for i in range(4)
        )
    )
    return graph, state


@pytest.mark.asyncio
async def test_read_batch_uses_slots_but_delivers_in_proposal_order():
    graph, state = _reads()
    active, peak = 0, 0
    second = asyncio.Event()

    async def execute(_, call):
        nonlocal active, peak
        i = call["arguments"]["i"]
        active += 1
        peak = max(peak, active)
        if i == 0:
            await second.wait()
        if i == 1:
            second.set()
        await asyncio.sleep(0)
        active -= 1
        if i == 2:
            raise ValueError("not public")
        return ToolResult.success(i)

    graph._execute_published_read = execute
    state.update(await graph.tool_proposal(state))
    state.update(await graph.policy(state))
    state.update(await asyncio.wait_for(graph.read_execute(state), 2))
    assert peak == 2 and active == 0
    update = await graph.observation(state)
    delivered = update["messages"][-4:]
    assert [message.tool_call_id for message in delivered] == [f"id{i}" for i in range(4)]
    assert [json.loads(message.content).get("data") for message in delivered] == [0, 1, None, 3]
    assert "not public" not in str(update)


@pytest.mark.asyncio
async def test_read_cancellation_joins_siblings_and_suppresses_waiting_calls():
    graph, state = _reads()
    active, ended = [], []
    started = asyncio.Event()

    async def execute(_, call):
        active.append(call["tool_call_id"])
        if len(active) == 2:
            started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(call["tool_call_id"])

    graph._execute_published_read = execute
    state.update(await graph.tool_proposal(state))
    state.update(await graph.policy(state))
    task = asyncio.create_task(graph.read_execute(state))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(active) == sorted(ended) == ["id0", "id1"]


@pytest.mark.asyncio
async def test_duplicate_ids_rejected_before_execution_and_research_policy_injectable():
    graph, state = _reads()

    class Custom(ResearchPolicy):
        @staticmethod
        def rewrite(state, run, name, normalized_arguments, calls):
            normalized_arguments["custom"] = True

    graph.service.domain_policies = RuntimeDomainPolicies(research=Custom())
    update = await graph.tool_proposal(state)
    assert update["proposed_tool_calls"][0]["arguments"]["custom"]
    state["model_response"].tool_calls = (state["model_response"].tool_calls[0],) * 2
    assert (await graph.tool_proposal(state))["failure_code"] == "MODEL_BAD_RESPONSE"
