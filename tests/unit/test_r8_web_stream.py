"""Cancellation while an SSE read is outstanding, through the production ASGI stack."""

import asyncio

import httpx
import pytest

from packages.core.http.admission import InProcessAdmissionController
from tests.unit.test_durable_run_stream import make_event
from tests.unit.test_review_run_admission_asgi import RUNS, TURNS, _post_stream, api  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [RUNS, TURNS])
@pytest.mark.parametrize("frames", [0, 1])
async def test_disconnect_during_read(api, path, frames):  # noqa: F811
    reading = asyncio.Event()
    closed = []

    async def events(*args, **kwargs):
        try:
            if frames:
                yield make_event(1)
            reading.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            closed.append(True)

    api.service.stream = events
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "method": "POST",
        "path": path + "/stream",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    sent = []

    async def receive():
        if not body_sent.is_set():
            body_sent.set()
            return {"type": "http.request", "body": b'{"input_text":"hello"}'}
        await reading.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        assert api.controller.snapshot().inflight == 1
        sent.append(message)

    body_sent = asyncio.Event()
    async with asyncio.timeout(3):
        await api.app(scope, receive, send)
    assert api.controller.snapshot().inflight == 0
    assert len(sent) == 1 + frames
    assert closed == [True]
    api.service.close_unstarted_stream.assert_not_awaited()
    await _post_stream(api, path, 1)
    assert api.controller.snapshot().accepted == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [RUNS, RUNS + "/stream", TURNS, TURNS + "/stream"])
async def test_cancel_queued_creation_before_auth(api, path):  # noqa: F811
    controller = InProcessAdmissionController(max_inflight=1, max_queue_depth=1)
    api.app.state.run_admission_controller = controller
    async with (
        controller.admit(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client,
    ):
        request = asyncio.create_task(client.post(path, json={"input_text": "hello"}))
        async with asyncio.timeout(2):
            while not controller.snapshot().waiting and not request.done():
                await asyncio.sleep(0)
            assert controller.snapshot().waiting == 1
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        assert controller.snapshot().waiting == 0
        assert controller.snapshot().inflight == 1
        api.auth.assert_not_called()
        api.app.state.db_session_factory.assert_not_called()
        api.resolve_queue.assert_not_called()
        api.queue.enqueue.assert_not_awaited()
    async with controller.admit():
        assert controller.snapshot().accepted == 2
