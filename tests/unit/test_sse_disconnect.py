"""A client may leave just as the last read of an SSE subscription completes."""

import asyncio

import pytest

from packages.agent_runtime.streaming.sse import sse_frames


@pytest.mark.asyncio
async def test_disconnect_after_heartbeat_observes_end_of_subscription():
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    errors = []
    events = asyncio.Queue()
    ended = asyncio.Event()

    async def subscription():
        while (event := await events.get()) is not None:
            yield event
        ended.set()

    frames = sse_frames(subscription(), heartbeat_seconds=0)
    loop.set_exception_handler(lambda _, context: errors.append(context["exception"]))
    try:
        assert await anext(frames) == ": heartbeat\n\n"
        events.put_nowait(None)
        await ended.wait()
        # The read has finished, but the client has not requested the next frame.
        await frames.aclose()
        assert not errors
    finally:
        loop.set_exception_handler(previous)
