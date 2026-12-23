"""Offline per-commit progress, accounting and speech admission."""

import pytest

from packages.voice import provider
from packages.voice.contracts import Usage, VoiceError
from tests.unit import test_voice_provider as base

adapter = base.adapter
tls = base.tls
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("second", [False, True])
@pytest.mark.parametrize("stage", ["response", "committed", "first_audio", "more_audio", "receipt"])
async def test_timeout_is_local_to_one_commit(adapter, monkeypatch, second, stage):
    service, sockets = adapter
    usage = Usage()
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        if second:
            ws.push("input_text_buffer.committed", item_id="previous")
            ws.audio("previous", characters=9)
            await base.collect(speak("第一段"))
        if stage != "response":
            ws.push("input_text_buffer.committed", item_id="current")
        if stage in ("first_audio", "more_audio", "receipt"):
            ws.push("response.created", response={"id": "current"})
        if stage in ("more_audio", "receipt"):
            ws.push("response.audio.delta", response_id="current", delta="AQI=")
        if stage == "receipt":
            ws.push("response.audio.done", response_id="current")

        async def receive():
            if ws.events.empty():
                raise TimeoutError
            return ws.events.get_nowait()

        monkeypatch.setattr(ws, "recv", receive)
        with pytest.raises(VoiceError, match="^voice_tts_timeout$") as error:
            await base.collect(speak("待合成段"))
        assert error.value.tts_wait == stage
        with pytest.raises(VoiceError, match="^voice_speaker_unavailable$"):
            await base.collect(speak("不得重发"))
    assert usage == Usage(tts_characters=9 if second else 0, complete=False)
    assert ws.closed and len(sockets) == 1
    assert [e["type"] for e in ws.sent] == [
        "session.update",
        *(["input_text_buffer.append", "input_text_buffer.commit"] * (1 + int(second))),
    ]


async def test_ack_does_not_extend_deadline(adapter, monkeypatch):
    service, sockets = adapter
    usage = Usage()
    now = 0
    monkeypatch.setattr(provider, "_clock", lambda: now)
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        ws.push("input_text_buffer.committed", item_id="pending")
        ws.audio("late", characters=3)
        recv = ws.recv

        async def delayed():
            nonlocal now
            now += provider._TTS_PROGRESS_SECONDS
            return await recv()

        monkeypatch.setattr(ws, "recv", delayed)
        with pytest.raises(VoiceError, match="^voice_tts_timeout$") as error:
            await base.collect(speak("测试"))
        assert error.value.tts_wait == "committed"
    assert now == provider._TTS_PROGRESS_SECONDS
    assert usage == Usage(complete=False)


async def test_pause_only_never_sent_and_technical_symbols_preserved(adapter):
    service, sockets = adapter
    usage = Usage()
    symbols = ["+", "−", "≤", "∑", "#", "::", "!= ", "=>", "()", "...", "，C++。"]
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        for text in ("。", "，、；：", " \n！？…\u200b", "“ ”", "\t\u3000"):
            with pytest.raises(VoiceError, match="^voice_text$"):
                await base.collect(speak(text))
        assert [e["type"] for e in ws.sent] == ["session.update"]
        for i, text in enumerate(symbols):
            ws.audio(str(i), characters=1)
            await base.collect(speak(text))
    assert [e["text"] for e in ws.sent if e["type"] == "input_text_buffer.append"] == symbols
    assert usage == Usage(tts_characters=len(symbols))
