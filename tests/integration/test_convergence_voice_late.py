"""DEV08: compare post-first-frame delivery across independent PostgreSQL pools."""

import asyncio
import json
from contextlib import aclosing

import pytest
from fastapi import WebSocket

from apps.api.routes.voice import Media
from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_binding import CoachBindings
from tests.integration.test_convergence_voice_pg import _revoke, db_factory, workers
from tests.integration.test_thread_history_m3 import TEST_DATABASE_URL

__all__ = ["db_factory", "workers"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

FIRST = b"\x01\x00" * 480
LATE = b"\x02\x00" * 480
ANSWER = "Synthetic late answer."


@pytest.mark.parametrize("kind", ["pcm", "done"])
@pytest.mark.parametrize("revoke", [False, True], ids=["retained", "revoked"])
async def test_late_delivery_after_first_audio(workers, kind, revoke, record_property):
    # Each late event is the first operation after the remote decision on its
    # own stream. A denied PCM cannot mask a missing final authorization check.
    w = workers
    frames = []

    async def connect():
        return {"type": "websocket.connect"}

    async def send(message):
        if message["type"] == "websocket.accept":
            return
        assert message["type"] == "websocket.send"
        frames.append(message["bytes"] if "bytes" in message else json.loads(message["text"]))

    ws = WebSocket(w.ws.scope, receive=connect, send=send)
    await ws.accept()
    # No local listener or idle polling. Only the live delivery check on the
    # reader pool can observe the writer's committed change.
    stop = asyncio.Event()
    async with aclosing(Media(ws, w.grant, stop)) as media:
        media.committed = media.started
        await media.emit(FIRST)
        assert frames == [FIRST] and media.output_size == len(FIRST)
        assert not media.denied.is_set()

        if revoke:
            await _revoke(w)
        else:
            thread = await CoachBindings(w.remote).require(w.context, **w.keys)
            assert thread == w.grant.thread_id
        assert not stop.is_set() and not media.denied.is_set()
        assert frames == [FIRST]

        late = media.emit(LATE) if kind == "pcm" else media.deliver_done(ANSWER)
        if revoke:
            with pytest.raises(AgentHubError) as error:
                await late
            expected = (403, "FORBIDDEN") if kind == "pcm" else (404, "THREAD_NOT_FOUND")
            assert (error.value.status_code, error.value.code) == expected
            assert media.denied.is_set()
            assert frames == [FIRST]
        else:
            await late
            assert not media.denied.is_set()
            if kind == "pcm":
                assert frames == [FIRST, LATE]
            else:
                assert frames == [
                    FIRST,
                    {"type": "done", "text": ANSWER, "intent": media.stats.intent},
                ]
        assert media.output_size == len(FIRST) + (len(LATE) if not revoke and kind == "pcm" else 0)
        record_property("late_frames_delivered", len(frames) - 1)
