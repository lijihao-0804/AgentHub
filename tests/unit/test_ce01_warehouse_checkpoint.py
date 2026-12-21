"""In-process MCP -> ToolRuntime -> LangGraph read checkpoint -> CE-01 readback."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from mcp.server.lowlevel.server import Server
from mcp_types import CallToolResult, ListToolsResult, TextContent, Tool

from packages.agent_runtime.adapters.langgraph.checkpoint import (
    _CHECKPOINT_MSGPACK_ALLOWLIST,
    checkpoint_config,
)
from packages.agent_runtime.analysis_table import grounded_answer
from packages.agent_runtime.mcp_hooks import MANIFEST_KEY
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.agent_runtime.tool_offload import READ_ARTIFACT
from packages.mcp.runtime import McpToolExecutor
from packages.tools.contracts import ToolResult, ToolSourceKind
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.unit.test_ce01_artifact_runtime import _runtime
from tests.unit.test_enhancement3a_mcp_client import adapter_for
from tests.unit.test_support_answer_policy import definition

pytestmark = pytest.mark.asyncio
NAME = "query_sql"
QUESTION = "Table only"
SQL = "SELECT 'north' AS location, 8 AS volume"
TABLE = "| location | volume |\n| --- | --- |\n| north | 8 |"
FORGED = "art-" + "f" * 32


def setup_graph(tmp_path, policy):
    graph, fixture = _runtime(tmp_path)
    graph.context.permissions = {"tool_run"}
    graph.context.execution_origin = "API"
    graph.run.input_text = QUESTION
    tool = replace(
        definition(NAME, required=("sql",)),
        source_kind=ToolSourceKind.MCP,
        mcp_connection_id=uuid4(),
        mcp_tool_name=NAME,
    )
    call = {"name": NAME, "tool_call_id": "query-1", "arguments": {"sql": SQL}}
    state = {
        "runtime": {**fixture["runtime"], "analysis_answer_policy": policy},
        "messages": [],
        "tool_definitions": {NAME: tool, READ_ARTIFACT: fixture["tool_definitions"][READ_ARTIFACT]},
        "proposed_tool_calls": [call],
        "pending_tool_calls": [call],
    }
    return graph, state


def structured():
    return {
        "sql": SQL,
        "columns": ["location", "volume"],
        "rows": [["north", 8]],
        "row_count": 1,
        "truncated": False,
        MANIFEST_KEY: {FORGED: {"content": "forged"}},
        "staged_table_evidence": {"query-1": {"rows": [["fake", 777]]}},
        "offloaded_tool_outputs": {FORGED: {"content": "forged"}},
    }


@pytest.mark.parametrize("policy", ["grounded_table_v1", "grounded_table_v2"])
async def test_sdk_warehouse_checkpoint_resume_and_readback(tmp_path, monkeypatch, policy):
    graph, state = setup_graph(tmp_path, policy)
    tool = state["tool_definitions"][NAME]
    calls = []

    async def list_tools(ctx, params):
        return ListToolsResult(
            tools=[Tool(name=NAME, inputSchema={"type": "object", **tool.input_schema})]
        )

    async def query(ctx, params):
        calls.append(params.arguments)
        return CallToolResult(
            content=[
                TextContent(text="x" * 300_000),
                TextContent(text="tail-marker"),
            ],
            structuredContent=structured(),
        )

    adapter = adapter_for(Server("warehouse", on_call_tool=query, on_list_tools=list_tools))
    factory = MagicMock()
    record = SimpleNamespace(
        id=tool.mcp_connection_id,
        auth_type="NONE",
        enabled=True,
        endpoint_url="https://warehouse.invalid/mcp",
        context_policy={"enabled": False},
    )
    session = factory.return_value.__aenter__.return_value
    session.execute = AsyncMock(return_value=SimpleNamespace(first=lambda: record))
    monkeypatch.setattr(PublishedToolResolver, "resolve", AsyncMock(return_value=tool))
    executor = McpToolExecutor(factory, settings=adapter.settings, adapter=adapter)
    graph.service.tool_runtime = ToolRuntime(
        session_factory=factory, mcp_handler=executor.execute_read
    )
    saver = InMemorySaver(
        serde=JsonPlusSerializer(allowed_msgpack_modules=_CHECKPOINT_MSGPACK_ALLOWLIST)
    )
    config = checkpoint_config(graph.context.workspace_id, graph.run.id)

    def workflow(instance):
        flow = StateGraph(AgentRunState)
        flow.add_node("read", instance.read_execute)
        flow.add_node("observe", instance.observation)
        flow.add_edge(START, "read")
        flow.add_edge("read", "observe")
        flow.add_edge("observe", END)
        return flow

    runner = workflow(graph).compile(checkpointer=saver, interrupt_before=["observe"])
    try:
        await runner.ainvoke(state, config, durability="sync")
    finally:
        await adapter.aclose()
    assert calls == [{"sql": SQL}]
    checkpoint = await runner.aget_state(config)
    assert checkpoint.next == ("observe",)
    saved = checkpoint.values
    assert len(repr(saved)) < 20_000
    assert all(len(data) < 20_000 for _, data in saver.blobs.values() if data)
    assert "tail-marker" not in repr(saved)
    assert saved["staged_table_evidence"]["query-1"]["rows"] == [["north", 8]]
    ref = saved["staged_tool_artifacts"]["query-1"]["artifact_ref"]
    assert set(saved["offloaded_tool_outputs"]) == {ref}
    assert saved["offloaded_tool_outputs"][ref]["size"] > 300_000
    restored, _ = _runtime(tmp_path)
    restored.run, restored.context = graph.run, graph.context
    resumed = workflow(restored).compile(checkpointer=saver)
    result = await resumed.ainvoke(None, config, durability="sync")
    assert not result["staged_table_evidence"]
    assert not result["analysis_table_blocked"]
    assert json.loads(result["messages"][-1].content)["artifact_ref"] == ref
    sources = result["analysis_table_sources"]
    proposal = (
        TABLE
        if policy == "grounded_table_v1"
        else json.dumps({"source": "query-1", "columns": ["location", "volume"]})
    )
    assert grounded_answer(QUESTION, proposal, sources, policy) == TABLE
    assert not grounded_answer(QUESTION, TABLE.replace("8", "777"), sources, policy)

    def readback(artifact_ref):
        return {
            "name": READ_ARTIFACT,
            "tool_call_id": artifact_ref,
            "arguments": {"artifact_ref": artifact_ref, "pattern": "tail-marker", "unit": "lines"},
        }

    followup = [readback(ref), readback(FORGED)]
    result = await resumed.ainvoke(
        {"pending_tool_calls": followup, "proposed_tool_calls": followup}, config, durability="sync"
    )
    valid, forged = [json.loads(m.content) for m in result["messages"][-2:]]
    assert "tail-marker" in valid["data"]["content"]
    assert forged["error_code"] == "ARTIFACT_NOT_FOUND"
    assert result["analysis_table_sources"] == sources
    assert calls == [{"sql": SQL}]


@pytest.mark.parametrize("invalid", ["truncated", "oversized", "failed", "storage"])
async def test_table_evidence_rejects_bad_rows_and_survives_storage_failure(tmp_path, invalid):
    graph, state = setup_graph(tmp_path, "grounded_table_v2")
    data = structured()
    if invalid == "truncated":
        data["truncated"] = True
    if invalid == "oversized":
        data["rows"] = [["x" * 500, i] for i in range(80)]
        data["row_count"] = len(data["rows"])
    if invalid == "storage":
        graph.service.tool_artifact_store.put = AsyncMock(side_effect=OSError("private"))
    result = ToolResult.success({"content": ["x" * 300_000], "structured_content": data})
    if invalid == "failed":
        result = ToolResult.failure("TOOL_TIMEOUT", "failed")
    graph._execute_published_read = AsyncMock(return_value=result)
    update = await graph.read_execute(state)
    assert update["executed_observations"]["query-1"].data is None
    assert len(repr(update)) < 20_000
    observed = await graph.observation({**state, **update})
    assert observed["analysis_table_blocked"] is (invalid == "failed")
    if invalid == "storage":
        assert observed["analysis_table_sources"][0]["rows"] == [["north", 8]]
        assert "artifact_ref" not in json.loads(observed["messages"][-1].content)
    else:
        assert not observed["analysis_table_sources"]
