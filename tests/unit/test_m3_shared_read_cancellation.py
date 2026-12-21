"""Real research gateway, Worker session locks and JSON checkpoint replay."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.research_runtime import execute_research_subagents as run
from packages.tools.contracts import ToolResult
from tests.unit.test_research_p1rt import READ, child, follow
from tests.unit.test_research_reentry import checkpoint
from tests.unit.test_research_runtime import ARGS, RESPONSE, TASK, harness

pytestmark = pytest.mark.asyncio


def statuses(result):
    return [row["status"] for row in result.data["subagent_results"]]


@pytest.mark.parametrize("failure", ["deadline", "timeout", "cancelled_future"])
async def test_followup_after_interrupted_owner_gets_fresh_read_and_terminal_receipts(failure):
    graph, state, send, budget = harness()
    sid = child(await run(graph, state, ARGS))["subagent_id"]
    store = checkpoint(graph, state)
    state["runtime"]["research_subagents"]["per_worker_timeout_seconds"] = 0.15
    send.reset_mock()
    send.side_effect = [READ, READ, RESPONSE]
    args = {"subtasks": [follow(sid, q)["subtasks"][0] for q in ("First", "Second")]}

    async def read(*_):
        if graph._execute_published_read.await_count == 1:
            if failure == "deadline":
                await asyncio.Event().wait()
            if failure == "timeout":
                raise TimeoutError
            fut = asyncio.get_running_loop().create_future()
            fut.cancel()
            await fut
        return ToolResult.success({"title": "synthetic"})

    graph._execute_published_read = AsyncMock(side_effect=read)
    first = await asyncio.wait_for(run(graph, state, args), 2)
    assert statuses(first) == ["FAILED", "SUCCEEDED"]
    assert first.error_code is None
    assert graph._execute_published_read.await_count == state["physical_read_count"] == 2
    assert send.await_count == 3
    budget.mark_unknown_outcome.assert_not_awaited()
    slots = sorted(store["results"].values(), key=lambda c: c["receipts"][0]["worker_slot"])
    assert len(slots) == 2 and all(not c["trace"]["unknown"] for c in slots)
    assert slots[0]["trace"]["failed"] and slots[1]["trace"]["session_id"] == sid
    assert [len(c["receipts"]) for c in slots] == [1, 2]

    send.reset_mock(side_effect=True)
    state["usage_records"] = []
    replay = await run(graph, state, args)
    assert statuses(replay) == ["FAILED", "SUCCEEDED"]
    send.assert_not_awaited()
    assert graph._execute_published_read.await_count == 2
    state["model_round_count"] += 1
    assert statuses(await run(graph, state, ARGS)) == ["SUCCEEDED"]
    send.assert_awaited_once()


async def test_inflight_waiter_does_not_inherit_owner_cancellation():
    graph, state, send, _ = harness()
    store = checkpoint(graph, state)
    send.return_value = READ
    both = {"subtasks": [TASK, dict(TASK, objective="Different question")]}

    async def read(*_):
        # Let the second model finish and join the first in-flight read.
        while send.await_count < 2:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    graph._execute_published_read = AsyncMock(side_effect=read)
    result = await asyncio.wait_for(run(graph, state, both), 2)
    assert statuses(result) == ["FAILED", "FAILED"]
    assert result.data["orchestration_metrics"]["duplicate_tool_calls_prevented"] == 1
    graph._execute_published_read.assert_awaited_once()
    assert len(store["results"]) == 2
    assert all(
        c["trace"]["failed"] and not c["trace"]["unknown"] for c in store["results"].values()
    )


async def test_unknown_read_stays_shared_and_fences_next_round():
    graph, state, send, _ = harness()
    store = checkpoint(graph, state)
    send.return_value = READ
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.failure("UNKNOWN_OUTCOME", "Unconfirmed")
    )
    args = {"subtasks": [TASK, dict(TASK, objective="Check another section")]}
    result = await run(graph, state, args)
    assert statuses(result) == ["UNKNOWN_OUTCOME", "UNKNOWN_OUTCOME"]
    assert len(store["results"]) == 2
    assert all(c["trace"]["unknown"] for c in store["results"].values())
    for state["model_round_count"] in (1, 2):
        assert (await run(graph, state, args)).error_code == "UNKNOWN_OUTCOME"
    graph._execute_published_read.assert_awaited_once()
    assert send.await_count == 2


@pytest.mark.parametrize("in_model", [False, True])
@pytest.mark.parametrize("parent", ["task", "event"])
async def test_parent_cancel_preserves_dispatch_truth_and_prevents_replay(
    monkeypatch, in_model, parent
):
    graph, state, send, budget = harness()
    store = checkpoint(graph, state)
    entered = asyncio.Event()
    stop = asyncio.Event()

    async def watch_parent(graph, cancelled):
        await stop.wait()
        cancelled.set()

    monkeypatch.setattr("packages.agent_runtime.research_progress.watch_parent", watch_parent)

    async def blocked(*_):
        entered.set()
        await asyncio.Event().wait()

    if in_model:
        send.side_effect = blocked
    else:
        send.return_value = READ
        graph._execute_published_read = AsyncMock(side_effect=blocked)

    async with asyncio.timeout(2):
        active = asyncio.create_task(run(graph, state, ARGS))
        await entered.wait()
        if parent == "task":
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
        else:
            stop.set()
            result = await active
            assert statuses(result) == ["UNKNOWN_OUTCOME" if in_model else "CANCELLED"]

    (saved,) = store["results"].values()
    assert saved["trace"]["cancelled"] and saved["trace"]["failed"]
    assert saved["trace"]["unknown"] is in_model
    assert saved["receipts"][0]["attempt_status"] == ("CANCELLED" if in_model else "SUCCEEDED")
    assert budget.mark_unknown_outcome.await_count == int(in_model)
    state["usage_records"] = []
    replay = await run(graph, state, ARGS)
    if in_model:
        assert replay.error_code == "UNKNOWN_OUTCOME"
        state["model_round_count"] += 1
        assert (await run(graph, state, ARGS)).error_code == "UNKNOWN_OUTCOME"
    else:
        assert statuses(replay) == ["CANCELLED"]
        graph._execute_published_read.assert_awaited_once()
    send.assert_awaited_once()
