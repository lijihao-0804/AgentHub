from __future__ import annotations

import os
from typing import TypedDict
from uuid import uuid4

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde import jsonplus
from langgraph.graph import END, START, StateGraph

from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter, checkpoint_dsn
from packages.model_gateway.contracts import ModelCapabilities

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Set AGENTHUB_TEST_DATABASE_URL to run LangGraph PostgreSQL restore tests.",
)


class RestoreState(TypedDict, total=False):
    capabilities: ModelCapabilities


@pytest.mark.integration
@pytest.mark.asyncio
async def test_checkpoint_restore_allows_historical_model_capabilities_under_strict_mode(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    thread_id = f"serde-restore:{uuid4()}"
    config = {"configurable": {"thread_id": thread_id}}
    original = ModelCapabilities(tool_calling=True, streaming=True)

    async def finish(state: RestoreState) -> dict[str, ModelCapabilities]:
        return {"capabilities": state["capabilities"]}

    builder = StateGraph(RestoreState)
    builder.add_node("finish", finish)
    builder.add_edge(START, "finish")
    builder.add_edge("finish", END)

    # Recreate a historical checkpoint using LangGraph's original default
    # serializer, then restore it through the allowlisted strict adapter.
    async with AsyncPostgresSaver.from_conn_string(
        checkpoint_dsn(TEST_DATABASE_URL)
    ) as checkpointer:
        graph = builder.compile(checkpointer=checkpointer)
        await graph.ainvoke({"capabilities": original}, config=config)

    monkeypatch.setenv("LANGGRAPH_STRICT_MSGPACK", "true")
    monkeypatch.setattr(jsonplus._lg_msgpack, "STRICT_MSGPACK_ENABLED", True)
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    async with adapter.checkpointer() as checkpointer:
        restored = await checkpointer.aget_tuple(config)

    assert restored is not None
    assert restored.checkpoint["channel_values"]["capabilities"] == original
    assert not [record for record in caplog.records if "unregistered type" in record.message]
