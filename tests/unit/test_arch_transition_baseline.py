"""A04 offline transition baseline for replay of committed child results."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolResult
from tests.unit.test_m5_research_terminal_errors import SEARCH, TWO_TASKS
from tests.unit.test_research_reentry import checkpoint
from tests.unit.test_research_runtime import RESPONSE, harness


@pytest.mark.asyncio
async def test_replay_unknown_child_outranks_terminal_sibling_without_redispatch():
    graph, state, send, _ = harness()
    store = checkpoint(graph, state)
    send.side_effect = [
        replace(RESPONSE, tool_calls=(ModelToolCall(SEARCH, {"query": query}, query),))
        for query in ("first", "second")
    ]
    terminal = "TOOL_REVISION_INTEGRITY_ERROR"
    read = graph._execute_published_read = AsyncMock(
        side_effect=[
            ToolResult.failure(terminal, "revision drift"),
            ToolResult.failure("UNKNOWN_OUTCOME", "reply lost"),
        ]
    )
    await execute_research_subagents(graph, state, TWO_TASKS)
    traces = {
        row["receipts"][0]["worker_slot"]: row["trace"] for row in store["results"].values()
    }
    assert traces[0]["error_code"] == terminal
    assert traces[1]["unknown"]

    # Re-enter before the parent saved its accounting patch.
    state.update(usage_records=[], physical_read_count=0)
    send.reset_mock()
    read.reset_mock()
    result = await execute_research_subagents(graph, state, TWO_TASKS)
    assert result.error_code == "UNKNOWN_OUTCOME"
    send.assert_not_awaited()
    read.assert_not_awaited()
    assert sorted(record["worker_slot"] for record in state["usage_records"]) == [0, 1]
    assert state["physical_read_count"] == 2