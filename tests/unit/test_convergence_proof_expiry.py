"""Signed grant expiry also matters between consent and sending the next frame."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.api.routes import voice
from packages.voice.contracts import VoiceError
from tests.unit.test_convergence_voice_grant import FRAME, NOW, _proof, grant

__all__ = ["grant"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suspended", [False, True])
async def test_expiry_closes_only_the_accepted_voice_request(monkeypatch, grant, suspended):
    expires = NOW + 60
    clock = [expires - (0.08 if suspended else 50)]
    monkeypatch.setattr(voice, "time", lambda: clock[0])
    frame = FRAME | {"proof": _proof(grant)}
    packets = asyncio.Queue()
    packets.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})
    entered = asyncio.Event()

    async def receive():
        if packets.empty():
            entered.set()
        return await packets.get()

    send = AsyncMock()
    socket = SimpleNamespace(receive=receive, send_json=send, send_bytes=send)
    first = asyncio.Event()
    media = voice.Media(socket, grant, first)
    listener = asyncio.create_task(media.receive())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert media.exercise.state is not None and not media.closed()
        if suspended:
            await asyncio.wait_for(first.wait(), timeout=2)
        else:
            clock[0] = expires
        with pytest.raises(VoiceError, match="revoked"):
            media.check_input()
        assert first.is_set()
        assert media.closed()
        send.assert_not_called()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await media.aclose()
    assert media.proof_timer.cancelled()
