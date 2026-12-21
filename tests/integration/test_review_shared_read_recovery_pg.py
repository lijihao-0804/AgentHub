"""Durable worker outcomes across a read deadline, parent cancellation and lost reply."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.research_runtime import execute_research_subagents as delegate
from packages.tools.contracts import ToolResult
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.ae6b_database_urls import require_isolated_test_database_url
from tests.unit.test_research_p1rt import READ, child, follow
from tests.unit.test_research_runtime import ARGS, RESPONSE, harness

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]
if TEST_DATABASE_URL:
    require_isolated_test_database_url(TEST_DATABASE_URL)


def _worker(factory, run):
    graph, state, send, _ = harness()
    graph.run = run
    graph.context.workspace_id = str(run.workspace_id)
    graph._checkpoint_active = True
    graph.execution_owner_token = None
    graph.service.session_factory = factory
    graph.service.model_attempt_budget_factory = None
    state["runtime"].pop("max_cost_micro_usd")
    state["model_round_count"] = 1
    return graph, state, send


async def _reload(factory, run_id):
    async with factory() as session:
        run = await session.get(AgentRun, run_id)
        await session.refresh(run, ["subtask_checkpoints"])
        return run


async def test_same_session_read_timeout_does_not_poison_followup_or_recovery(db_factory):
    _, run = await seed_run(db_factory)
    graph, state, send = _worker(db_factory, run)
    sid = child(await delegate(graph, state, ARGS))["subagent_id"]
    # The session lock makes the second lookup occur after the first owner exits.
    args = {"subtasks": [follow(sid, q)["subtasks"][0] for q in ("Find table", "Check table")]}
    state["model_round_count"] = 2
    state["runtime"]["research_subagents"]["per_worker_timeout_seconds"] = 1
    before = deepcopy(state)
    calls = []
    interrupted = asyncio.Event()

    async def read(_state, call):
        calls.append((call["name"], call["arguments"]))
        if len(calls) == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise
        return ToolResult.success({"chunk_id": "table", "text": "Table 3"})

    graph._execute_published_read = read
    first = replace(READ.tool_calls[0], arguments={"query": "Table 3"})
    second = replace(first, provider_tool_call_id="different-id")
    send.reset_mock()
    send.side_effect = [
        replace(READ, tool_calls=(first,)),
        replace(READ, tool_calls=(second,)),
        RESPONSE,
    ]
    result = await asyncio.wait_for(delegate(graph, state, args), 5)
    assert interrupted.is_set() and result.error_code is None
    assert calls == [("search_knowledge", {"query": "Table 3"})] * 2
    assert send.await_count == 3
    assert [r["status"] for r in result.data["subagent_results"]] == ["FAILED", "SUCCEEDED"]
    assert result.data["orchestration_metrics"]["timed_out_count"] == 1

    stored = await _reload(db_factory, run.id)
    patch = stored.subtask_checkpoints
    assert stored.status == "RUNNING" and stored.physical_read_count == 2
    assert patch["step_sequence"] == 2 and patch["physical_read_count"] == 2
    assert len(patch["results"]) == 2
    slots = {c["receipts"][0]["worker_slot"]: c for c in patch["results"].values()}
    assert slots[0]["trace"]["failed"] and slots[0]["trace"]["timed_out"]
    assert slots[1]["trace"]["raw_output"] == RESPONSE.content
    assert slots[1]["trace"]["session_id"] == sid
    for slot, count in ((0, 1), (1, 2)):
        assert not slots[slot]["trace"]["unknown"]
        assert [r["attempt_status"] for r in slots[slot]["receipts"]] == ["SUCCEEDED"] * count

    # Re-enter from the parent state preceding both children, with fresh process-local caches.
    recovered, _, replay_send = _worker(db_factory, stored)
    recovered._execute_published_read = AsyncMock()
    replay = await delegate(recovered, before, args)
    assert replay.error_code is None
    assert [r["status"] for r in replay.data["subagent_results"]] == ["FAILED", "SUCCEEDED"]
    replay_send.assert_not_awaited()
    recovered._execute_published_read.assert_not_awaited()
    assert len({r["child_receipt"] for r in before["usage_records"]}) == 4
    before["model_round_count"] = 3
    assert child(await delegate(recovered, before, ARGS))["status"] == "SUCCEEDED"
    replay_send.assert_awaited_once()
    assert (await _reload(db_factory, run.id)).subtask_checkpoints["step_sequence"] == 3


async def test_parent_cancel_during_read_reaches_owner_and_caller(db_factory):
    _, run = await seed_run(db_factory)
    graph, state, send = _worker(db_factory, run)
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def read(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    graph._execute_published_read = AsyncMock(side_effect=read)
    send.return_value = READ
    parent = asyncio.create_task(delegate(graph, state, ARGS))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        stored = await _reload(db_factory, run.id)
        (pending,) = stored.subtask_checkpoints["results"].values()
        assert pending["receipts"][0]["attempt_status"] == "SUCCEEDED"
        assert stored.physical_read_count == 1
    finally:
        parent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(parent, 3)
    assert cancelled.is_set()
    graph._execute_published_read.assert_awaited_once()
    send.assert_awaited_once()


async def test_lost_model_reply_blocks_same_and_later_round_dispatch(db_factory):
    _, run = await seed_run(db_factory)
    graph, state, send = _worker(db_factory, run)
    send.side_effect = TimeoutError("provider reply lost after dispatch")
    result = await delegate(graph, deepcopy(state), ARGS)
    assert result.error_code == "UNKNOWN_OUTCOME"
    send.assert_awaited_once()
    stored = await _reload(db_factory, run.id)
    (entry,) = stored.subtask_checkpoints["results"].values()
    assert entry["trace"]["unknown"]
    assert entry["receipts"][0]["attempt_status"] == "UNKNOWN"
    assert stored.physical_read_count == 0
    for number in (1, 2):
        recovered, _, retry = _worker(db_factory, stored)
        replay = await delegate(recovered, {**deepcopy(state), "model_round_count": number}, ARGS)
        assert replay.error_code == "UNKNOWN_OUTCOME"
        retry.assert_not_awaited()
    assert (await _reload(db_factory, run.id)).subtask_checkpoints == stored.subtask_checkpoints
