import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.coach_revocation import CoachStreamResponse, guarded_stream, revoke_subscribers
from packages.agent_runtime.events import AgentEvent
from packages.core.errors.exceptions import AgentHubError

pytestmark = pytest.mark.asyncio


async def test_revoked_after_event_read_but_before_framed_send():
    settings = SimpleNamespace(sse_heartbeat_seconds=10)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
    thread = uuid4()
    sent = []

    async def send(message):
        sent.append(message)

    async def events():
        # Queue the notification just before the reader task completes.
        asyncio.get_running_loop().call_soon(revoke_subscribers, request, thread)
        yield AgentEvent(
            sequence=1,
            type="message.delta",
            request_id="req",
            run_id=str(uuid4()),
            agent_version_id=str(uuid4()),
            timestamp=datetime.now(UTC),
            payload={"delta": "revoked material"},
        )

    response = CoachStreamResponse(request, thread, events(), AsyncMock())
    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), send)
    assert [part.get("body") for part in sent] == [None, b""]
    assert not request.app.state.coach_subscriptions


async def test_committed_revocation_blocks_all_local_readers_of_only_this_thread():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    one, two = uuid4(), uuid4()
    closed = []

    async def events(index):
        try:
            yield "before"
            yield "after"
        finally:
            closed.append(index)

    readers = [
        guarded_stream(request, thread, events(i), AsyncMock())
        for i, thread in enumerate([one, two, one])
    ]
    for reader in readers:
        assert await anext(reader) == "before"
    revoke_subscribers(request, one)
    assert [[e async for e in r] for r in readers] == [[], ["after"], []]
    assert sorted(closed) == [0, 1, 2]
    assert not request.app.state.coach_subscriptions


@pytest.mark.parametrize("during_check", [True, False])
async def test_revoked_before_first_read_closes_prepared_run(during_check):
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    thread = uuid4()
    close = AsyncMock()

    async def check():
        if during_check:
            revoke_subscribers(request, thread)
        else:
            raise AgentHubError("THREAD_NOT_FOUND", "Denied", 404)

    async def events():
        pytest.fail("revoked input reached model")
        yield

    assert [e async for e in guarded_stream(request, thread, events(), check, close)] == []
    close.assert_awaited_once_with()
    assert not request.app.state.coach_subscriptions
