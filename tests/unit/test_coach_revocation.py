from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.coach_revocation import guarded_stream, revoke_subscribers
from packages.core.errors.exceptions import AgentHubError

pytestmark = pytest.mark.asyncio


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
