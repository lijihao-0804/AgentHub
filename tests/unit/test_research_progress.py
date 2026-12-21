import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.events import AgentEventType, _validated_data
from packages.agent_runtime.research_progress import watch_parent
from packages.agent_runtime.research_runtime import execute_research_subagents
from tests.unit.test_research_runtime import ARGS, harness


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [True, False])
async def test_sanitized_progress_for_every_child(timeout):
    graph, state, send, _ = harness()
    graph._emit = AsyncMock()
    if timeout:

        async def blocked(*args, **kwargs):
            await asyncio.Event().wait()

        send.side_effect = blocked
        state["runtime"]["research_subagents"]["per_worker_timeout_seconds"] = 0.05
    await execute_research_subagents(graph, state, ARGS)
    events = []
    for call in graph._emit.await_args_list:
        kind, data = call.args
        assert kind == AgentEventType.SUBAGENT_PROGRESS
        events.append(_validated_data(kind, data))
        with pytest.raises(ValueError):
            _validated_data(kind, {**data, "task": "private"})
    assert [event["status"] for event in events] == [
        "STARTED",
        "TIMED_OUT" if timeout else "SUCCEEDED",
    ]
    assert events[0]["delegation_id"] == events[1]["delegation_id"]


@pytest.mark.asyncio
async def test_cancel_wakeup_reads_committed_state_and_releases_subscription():
    subscribed = asyncio.Event()
    wake = asyncio.Event()
    released = asyncio.Event()
    run = SimpleNamespace(id=uuid4())

    async def wait(*, timeout_seconds):
        assert timeout_seconds >= 1
        subscribed.set()
        await wake.wait()

    @asynccontextmanager
    async def subscribe(run_id):
        assert run_id == run.id
        try:
            yield SimpleNamespace(wait=wait)
        finally:
            released.set()

    graph = SimpleNamespace(
        run=run,
        service=SimpleNamespace(event_wakeup=SimpleNamespace(subscribe=subscribe)),
        _stop_if_requested=AsyncMock(side_effect=[None, {"run_status": "CANCELLED"}]),
    )
    cancelled = asyncio.Event()
    task = asyncio.create_task(watch_parent(graph, cancelled))
    await asyncio.wait_for(subscribed.wait(), 1)
    assert not cancelled.is_set()
    wake.set()
    await asyncio.wait_for(task, 0.3)
    assert released.is_set() and cancelled.is_set()
    assert graph._stop_if_requested.await_count == 2


@pytest.mark.asyncio
async def test_sibling_progress_commits_in_emission_order():
    from packages.agent_runtime.research_progress import progress_sink

    committed = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def emit(kind, data):
        if data["slot"] == 0:
            entered.set()
            await release.wait()
        committed.append(data["slot"])

    progress = progress_sink(SimpleNamespace(_emit=emit))
    first = asyncio.create_task(progress(0, "STARTED"))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(progress(1, "STARTED"))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert committed == [0, 1]
