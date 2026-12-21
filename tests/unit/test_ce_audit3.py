"""Offline stress and opt-in restart test via scripts.run_p0_pg_integrations --stress."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from langgraph.graph import END, START, StateGraph

from packages.agent_runtime.adapters.langgraph.checkpoint import (
    LangGraphCheckpointAdapter,
    checkpoint_config,
    configure_windows_asyncio_policy,
)
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.agent_runtime.working_state import PLAN_TASK, initial_notes, working_state_definition
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.tools.contracts import ToolResult
from tests.unit.test_ce01_artifact_runtime import _runtime


async def _batch(graph, state):
    barrier = asyncio.Barrier(2)

    async def huge(_, call):
        await asyncio.wait_for(barrier.wait(), 5)
        return ToolResult.success("汉" * 700_000 + call["tool_call_id"])

    graph._execute_published_read = huge
    state["runtime"]["working_state_enabled"] = True
    state["tool_definitions"][PLAN_TASK] = working_state_definition()
    plan = ModelToolCall(PLAN_TASK, {"revision": 0, "decisions": ["private-choice"]}, "p")
    messages = state["messages"][:4]
    calls = (*messages[-1].tool_calls, plan)
    messages[-1] = replace(messages[-1], tool_calls=calls)
    pending = [
        {"name": c.name, "arguments": c.arguments, "tool_call_id": c.provider_tool_call_id}
        for c in calls
    ]
    return dict(
        messages=messages,
        working_state=initial_notes("question"),
        runtime=state["runtime"],
        tool_definitions=state["tool_definitions"],
        pending_tool_calls=pending,
        proposed_tool_calls=pending,
    )


@pytest.mark.asyncio
async def test_parallel_overflow(tmp_path):
    graph, state = _runtime(tmp_path)
    state.update(await _batch(graph, state))
    state.update(await graph.read_execute(state))
    state.update(await graph.observation(state))
    gateway = AsyncMock(
        side_effect=[
            ModelGatewayError(
                ModelGatewayErrorCode.MODEL_BAD_RESPONSE, message="context_length_exceeded"
            ),
            ModelResponse(content="done", provider="test", model="test-model"),
        ]
    )
    graph.service.session_factory = nullcontext
    graph.service.model_gateway_factory = lambda _: SimpleNamespace(generate_resolved=gateway)
    graph.service.trace_sink = None
    result = await graph.model(state)
    assert result.get("final_output") == "done", result.get("failure_code")
    assert gateway.await_count == 2
    sizes = []
    for attempt in gateway.await_args_list:
        messages = attempt.args[-1].messages
        sizes.append(sum(len(m.content or "") for m in messages))
        tools = [m for m in messages if m.role == "tool"]
        assert [m.tool_call_id for m in tools] == ["c1", "c2", "p"]
        assert "private-choice" in messages[-1].content
        for item in tools[:2]:
            ref = json.loads(item.content)["artifact_ref"]
            page = await graph._tool_artifacts().read(
                state["offloaded_tool_outputs"],
                {"artifact_ref": ref, "offset": 700_000},
                budget=512,
            )
            assert page["content"] == item.tool_call_id
    assert sizes[1] < sizes[0]


@pytest.mark.asyncio
async def test_same_digest_different_scope(tmp_path):
    graph, _ = _runtime(tmp_path)
    owner = graph._tool_artifacts()
    manifests = {}
    args = dict(name="rows", result=ToolResult.success("a" * 10000), config={}, budget=512)
    ref = (await owner.stage(**args, manifests=manifests))["artifact_ref"]
    for other in (replace(owner, run_id=uuid4()), replace(owner, workspace_id=uuid4())):
        await other.stage(**args, manifests={})
        result = await other.read(manifests, {"artifact_ref": ref}, budget=512)
        assert result.get("error_code") == "ARTIFACT_UNAVAILABLE"


async def _worker(mode, root, workspace, run):
    from tests.support.ae6b_database_urls import require_isolated_test_database_url

    target = os.environ["AGENTHUB_TEST_DATABASE_URL"]
    url = require_isolated_test_database_url(target)
    assert url.host == "127.0.0.1" and url.port and not url.query
    assert url.database.startswith("p0_test_")
    adapter = LangGraphCheckpointAdapter(target)
    graph, state = _runtime(root)
    graph.context.workspace_id = workspace
    graph.run.id = UUID(run)
    config = checkpoint_config(workspace, run)
    builder = StateGraph(AgentRunState)
    builder.add_node("read", graph.read_execute)
    builder.add_node("observe", graph.observation)
    builder.add_edge(START, "read")
    builder.add_edge("read", "observe")
    builder.add_edge("observe", END)
    async with adapter.checkpointer() as saver:
        if mode == "write":
            await saver.conn.execute("CREATE SCHEMA IF NOT EXISTS langgraph_checkpoint")
            await saver.setup()
            runner = builder.compile(checkpointer=saver, interrupt_before=["observe"])
            await runner.ainvoke(await _batch(graph, state), config, durability="sync")
            assert (await runner.aget_state(config)).next == ("observe",)
            return
        runner = builder.compile(checkpointer=saver)
        for other in (checkpoint_config(uuid4(), run), checkpoint_config(workspace, uuid4())):
            assert not (await runner.aget_state(other)).values
        saved = await runner.aget_state(config)
        assert saved.next == ("observe",) and len(repr(saved.values)) < 30000
        result = await runner.ainvoke(None, config, durability="sync")
        assert result["working_state"]["revision"] == 1
        assert not result.get("memory_ids")
        assert "private-choice" not in result["messages"][-1].content
        assert "private-choice" in graph._admit_context({**state, **result}).messages[-1].content
        tools = result["messages"][-3:-1]
        assert [item.tool_call_id for item in tools] == ["c1", "c2"]
        owner = graph._tool_artifacts()
        for item in tools:
            ref = json.loads(item.content)["artifact_ref"]
            page = await graph._tool_artifacts().read(
                result["offloaded_tool_outputs"],
                {"artifact_ref": ref, "offset": 700000},
                budget=512,
            )
            assert page["content"] == item.tool_call_id
            for other in (replace(owner, run_id=uuid4()), replace(owner, workspace_id=uuid4())):
                denied = await other.read(
                    result["offloaded_tool_outputs"], {"artifact_ref": ref}, budget=512
                )
                assert denied["error_code"] == "ARTIFACT_UNAVAILABLE"
        for version, expected in ((0, 1), (1, 2)):
            call = {
                "name": PLAN_TASK,
                "tool_call_id": f"p{version}",
                "arguments": {"revision": version, "completed": ["verified"]},
            }
            update = {"pending_tool_calls": [call], "proposed_tool_calls": [call]}
            await runner.ainvoke(update, config, durability="sync")
            notes = (await runner.aget_state(config)).values["working_state"]
            assert notes["revision"] == expected and notes["decisions"] == ["private-choice"]
            assert notes["completed"] == ([] if version == 0 else ["verified"])


@pytest.mark.skipif(
    os.getenv("AGENTHUB_TEST_CE_RESTART") != "1", reason="requires empty disposable PostgreSQL"
)
def test_postgres_process_restart(tmp_path):
    workspace, run = str(uuid4()), str(uuid4())
    for mode in ("write", "resume"):
        subprocess.run(
            [sys.executable, "-m", __name__, mode, str(tmp_path), workspace, run],
            check=True,
            timeout=90,
        )


if __name__ == "__main__":
    configure_windows_asyncio_policy()
    asyncio.run(_worker(*sys.argv[1:]))
