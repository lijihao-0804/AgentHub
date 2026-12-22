"""Shutdown must not cut off the event recorder after subscriber EOF."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.api.app import create_app
from packages.agent_runtime.stream_hub import RunStreamHub, RunStreamRegistry
from packages.core.config.settings import Settings


@pytest.mark.asyncio
async def test_lifespan_drains_coach_events_after_eof_before_disposing_engine():
    app = create_app(Settings(testing=True))
    registry = RunStreamRegistry()
    order = []
    finishing = asyncio.Event()
    release = asyncio.Event()

    async def flush():
        finishing.set()
        await release.wait()
        order.append("recorded")

    async def serve():
        async with app.router.lifespan_context(app):
            app.state.db_engine = SimpleNamespace(
                dispose=AsyncMock(side_effect=lambda: order.append("disposed"))
            )
            app.state.coach_run_service = SimpleNamespace(stream_registry=registry)
            queue = asyncio.Queue()
            hub = RunStreamHub(
                run_id=uuid4(),
                source=queue,
                grace_seconds=None,
                abort=AsyncMock(),
                recorder=SimpleNamespace(start=Mock(), aclose=flush),
                on_closed=registry.discard,
            )
            registry.register(hub)
            hub.start()
            queue.put_nowait(None)
            await finishing.wait()
            assert hub.closed and registry.get(hub.run_id) is None
            assert hub.draining

    server = asyncio.create_task(serve())
    try:
        await asyncio.wait_for(finishing.wait(), 3)
        await asyncio.sleep(0)
        assert not order and not server.done()
    finally:
        release.set()
        await asyncio.wait_for(server, 3)
    assert order == ["recorded", "disposed"]
    assert app.state.coach_run_service is None
    assert len(registry) == 0
