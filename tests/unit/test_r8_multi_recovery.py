"""Offline fault injection at the worker and parent graph boundaries."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.events import AgentEventType
from packages.agent_runtime.research_runtime import execute_research_subagents as delegate
from packages.tools.contracts import ToolResult
from tests.unit.test_m1_research_dispatch_identity import setup_round
from tests.unit.test_m5_research_terminal_errors import TWO_TASKS, _load_catalog, _parent
from tests.unit.test_research_p1rt import READ, child, follow
from tests.unit.test_research_reentry import checkpoint
from tests.unit.test_research_runtime import ARGS, RESPONSE, harness

pytestmark = pytest.mark.asyncio
INTEGRITY = "TOOL_REVISION_INTEGRITY_ERROR"


@pytest.mark.parametrize("limit", [1, 2])
async def test_handler_timeout_releases_cache_but_never_refunds_read(limit):
    graph, state, send = _parent()
    handler, _ = await _load_catalog(graph, state)
    handler.side_effect = [TimeoutError(), {"title": "recovered"}]
    state["runtime"].update(max_tool_calls=limit, max_parallel_reads=1)
    sid = child(await delegate(graph, state, ARGS))["subagent_id"]
    args = {"subtasks": [follow(sid, q)["subtasks"][0] for q in ("First", "Second")]}
    seen = []

    async def respond(profile, credential, request):
        last = request.messages[-1]
        if last.role != "tool":
            return READ
        seen.append(json.loads(last.content))
        return RESPONSE

    send.side_effect = respond
    result = await delegate(graph, state, args)
    assert result.error_code is None
    assert seen[0]["error"] == "TOOL_TIMEOUT"
    assert handler.await_count == state["physical_read_count"] == limit
    if limit == 1:
        assert seen[1]["error"] == "AGENT_MAX_TOOL_CALLS_EXCEEDED"
    else:
        assert seen[1]["title"] == "recovered"


async def test_terminal_child_prevents_new_sibling_dispatch_on_partial_recovery():
    graph, state, send, _ = harness()
    store = checkpoint(graph, state)
    send.return_value = READ
    graph._execute_published_read = AsyncMock(return_value=ToolResult.failure(INTEGRITY, "drift"))
    assert (await delegate(graph, state, TWO_TASKS)).error_code == INTEGRITY
    # Simulate a crash after slot 0 committed, before slot 1 persisted its intent.
    store["results"] = {
        k: v for k, v in store["results"].items() if v["receipts"][0]["worker_slot"] == 0
    }
    state.update(usage_records=[], physical_read_count=0)
    send.reset_mock()
    graph._execute_published_read.reset_mock()
    replay = await delegate(graph, state, TWO_TASKS)
    assert replay.error_code == INTEGRITY
    send.assert_not_awaited()
    graph._execute_published_read.assert_not_awaited()
    assert state["physical_read_count"] == 1
    assert len(state["usage_records"]) == 1


@pytest.mark.parametrize("code", ["UNKNOWN_OUTCOME", INTEGRITY])
async def test_progress_failure_cannot_hide_child_stop_after_catalog_rotation(code):
    graph, state, send, _, store = setup_round("get_ticket", False)
    if code == "UNKNOWN_OUTCOME":
        send.side_effect = TimeoutError()
    else:
        send.return_value = replace(
            READ, tool_calls=(replace(READ.tool_calls[0], name="get_paper"),)
        )
        graph._execute_published_read = AsyncMock(return_value=ToolResult.failure(code, "drift"))

    async def emit(event, data):
        if event == AgentEventType.SUBAGENT_PROGRESS and data["status"] != "STARTED":
            raise OSError("progress recorder unavailable")

    graph._emit = emit
    state.update(await graph.read_execute(dict(state)))
    (saved,) = store["results"].values()
    if code == "UNKNOWN_OUTCOME":
        assert saved["trace"]["unknown"]
    else:
        graph._execute_published_read.assert_awaited_once()
        assert saved["trace"]["error_code"] == code
    observed = await graph.observation(state)
    assert observed["failure_code"] == code
    assert graph.after_observation(observed) == "finish"
    if code == "UNKNOWN_OUTCOME":
        assert observed["run_status"] == "NEEDS_ATTENTION"
    send.assert_awaited_once()
