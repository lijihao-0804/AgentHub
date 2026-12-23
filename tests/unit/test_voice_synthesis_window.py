"""Verify recording, commit and cancellation with a real WebSocket endpoint."""

from contextlib import asynccontextmanager

import pytest

from tests.unit import test_voice_transport as route

lab = route.lab


@pytest.mark.parametrize("action", ["commit", "cancel", "invalid"])
def test_only_valid_commit_opens_one_synthesizer(lab, action):
    trace = []
    original = lab.provider.speaker
    recognize = lab.provider.recognize

    async def hear(frames, usage):
        async def checked_frames():
            async for frame in frames:
                trace.append("frame")
                yield frame

        return await recognize(checked_frames(), usage)

    @asynccontextmanager
    async def speaker(usage):
        trace.append("speaker")
        async with original(usage) as speak:
            yield speak

    lab.provider.speaker = speaker
    lab.provider.recognize = hear
    with lab.open() as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_bytes(b"\x01\x00" * 1600)
        ws.send_json({"type": action})
        event = {"commit": "done", "cancel": "cancelled", "invalid": "error"}[action]
        route.until(ws, event)
    assert trace.count("speaker") == int(action == "commit")
    assert lab.ledger.finish.await_count == 1
    if action != "commit":
        assert "tts" not in lab.provider.calls


@pytest.mark.asyncio
async def test_waiting_window_rechecks_liveness_before_opening():
    import asyncio

    from apps.api.voice_service import AuthorizedProvider
    from packages.voice.contracts import Usage, VoiceError

    gate, stop = asyncio.Event(), asyncio.Event()
    p = AuthorizedProvider(None, None, None, stop, synthesis_window=gate)

    async def open_stream():
        async with p.speaker(Usage()):
            pytest.fail("no dispatch after revocation")

    task = asyncio.create_task(open_stream())
    await asyncio.sleep(0)
    assert not task.done()
    stop.set()
    gate.set()
    with pytest.raises(VoiceError, match="revoked"):
        await task
