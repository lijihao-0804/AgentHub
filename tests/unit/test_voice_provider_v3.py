"""Offline Qwen commit-mode transcripts. Protocol and implementation references:

https://help.aliyun.com/zh/model-studio/qwen-tts-realtime-client-events
https://help.aliyun.com/zh/model-studio/qwen-tts-realtime-server-events
https://github.com/livekit/agents/blob/949bea17/livekit-agents/livekit/agents/tts/stream_adapter.py
https://github.com/pipecat-ai/pipecat/blob/6f90397f/src/pipecat/services/tts_service.py
"""

import asyncio

import pytest

from packages.voice import provider as p
from packages.voice.contracts import Usage, VoiceError
from tests.unit import test_voice_provider as base

tls = base.tls
adapter = base.adapter
pytestmark = pytest.mark.asyncio


def commits(ws):
    return [e for e in ws.sent if e["type"] == "input_text_buffer.commit"]


@pytest.mark.parametrize("partial", [False, True])
async def test_control_and_silence_cannot_extend_audio_wait(adapter, monkeypatch, partial):
    service, sockets = adapter
    usage = Usage()
    now = 0
    monkeypatch.setattr(p, "_clock", lambda: now)
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        ws.audio("first", characters=4)
        await base.collect(speak("第一句"))
        if partial:
            ws.push("response.audio.delta", response_id="second", delta="AQI=")
        ws.push("response.content_part.added", response_id="second")
        ws.push("response.audio.delta", response_id="second", delta="AAA=")
        ws.push("response.output_item.done", response_id="second")
        ws.audio("second", characters=8)
        recv = ws.recv

        async def delayed():
            nonlocal now
            now += 4
            return await recv()

        ws.recv = delayed
        heard = []
        with pytest.raises(VoiceError, match="^voice_tts_timeout$") as failure:
            async for pcm in speak("第二句"):
                if any(pcm):
                    heard.append(pcm)
        assert heard == ([b"\x01\x02"] if partial else [])
        assert failure.value.tts_wait == ("more_audio" if partial else "first_audio")
        assert now == (16 if partial else 12)
        with pytest.raises(VoiceError, match="voice_speaker_unavailable"):
            await base.collect(speak("不得重发"))
    assert usage == Usage(tts_characters=4, complete=False)
    assert len(commits(ws)) == 2 and ws.closed and sockets == [ws]


@pytest.mark.parametrize("bad", ["anonymous", "mixed", "late", "after_audio", "early_finish"])
async def test_unattributed_or_late_pcm_and_receipts_never_cross_segments(adapter, bad):
    service, sockets = adapter
    usage = Usage()
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        ws.audio("a", characters=3)
        await base.collect(speak("甲"))
        ws.push("response.created", response={"id": "b"})
        if bad == "anonymous":
            ws.push("response.audio.delta", delta="AwQ=")
        elif bad == "mixed":
            ws.push(
                "response.done",
                response_id="b",
                response=dict(id="a", status="completed", usage={"characters": 3}),
            )
        elif bad == "late":
            ws.push("response.audio.delta", response_id="a", delta="AwQ=")
        elif bad == "after_audio":
            ws.push("response.audio.done", response_id="b")
        else:
            ws.push("session.finished")
        ws.audio("b", characters=9)
        with pytest.raises(VoiceError, match="^voice_(response|tts_incomplete)$"):
            await anext(speak("乙"))
    assert usage == Usage(tts_characters=3, complete=False)
    assert ws.closed and len(commits(ws)) == 2


async def test_blank_then_serial_commits_and_one_finish(adapter):
    service, sockets = adapter
    usage = Usage()
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        for text in ("", " \n\t", "\u3000", "\u200b\ufeff"):
            with pytest.raises(VoiceError, match="^voice_text$"):
                await base.collect(speak(text))
        assert len(ws.sent) == 1
        for rid, count in (("a", 2), ("b", 5)):
            ws.push("input_text_buffer.committed", item_id=rid)
            ws.push("response.created", response={"id": rid})
            ws.push("response.audio.delta", response_id=rid, delta="AQI=")
            ws.push("response.audio.done", response_id=rid)
            ws.push("response.output_item.done", response_id=rid)
            ws.push(
                "response.done",
                response=dict(id=rid, status="completed", usage={"characters": count}),
            )
            assert await base.collect(speak("原 文")) == [b"\x01\x02"]
    assert usage == Usage(tts_characters=7)
    assert [e["type"] for e in ws.sent] == [
        "session.update",
        *(["input_text_buffer.append", "input_text_buffer.commit"] * 2),
        "session.finish",
    ]
    assert len({e["event_id"] for e in ws.sent}) == len(ws.sent)


async def test_cold_handshake_timeout_closes_without_commit(adapter, monkeypatch):
    service, sockets = adapter
    usage = Usage()

    async def stalled(self):
        raise TimeoutError("private")

    monkeypatch.setattr(base.Socket, "recv", stalled)
    with pytest.raises(VoiceError, match="^voice_handshake_timeout$"):
        async with service.speaker(usage):
            pytest.fail("unexpected handshake")
    (ws,) = sockets
    assert not ws.sent and ws.closed and not usage.complete and not service._asr_closes


async def test_cancel_while_waiting_for_receipt_does_not_reopen(adapter):
    service, sockets = adapter
    usage = Usage()
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        ws.push("response.audio.delta", response_id="r", delta="AQI=")
        stream = speak("半句")
        await anext(stream)
        waiting = asyncio.Event()

        async def stall():
            waiting.set()
            await asyncio.Future()

        ws.recv = stall
        task = asyncio.create_task(anext(stream))
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        ws.audio("r", characters=6)
        with pytest.raises(VoiceError, match="voice_speaker_unavailable"):
            await base.collect(speak("下一句"))
    assert ws.closed and len(commits(ws)) == 1 and usage == Usage(complete=False)


async def test_scope_exit_during_append_never_commits(adapter):
    service, sockets = adapter
    usage = Usage()
    sent = asyncio.Event()
    release = asyncio.Event()
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        send = ws.send

        async def blocked(raw):
            await send(raw)
            sent.set()
            await release.wait()

        ws.send = blocked
        task = asyncio.create_task(base.collect(speak("未提交")))
        await asyncio.wait_for(sent.wait(), 1)
    release.set()
    with pytest.raises(VoiceError, match="voice_speaker_unavailable"):
        await task
    assert ws.closed and not commits(ws) and usage == Usage(complete=False)


async def test_no_audio_keeps_only_actual_receipt(adapter):
    service, sockets = adapter
    usage = Usage()
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        ws.push("response.done", response=dict(id="a", status="completed", usage={"characters": 7}))
        with pytest.raises(VoiceError, match="voice_tts_incomplete"):
            await base.collect(speak("没有音频"))
    assert usage == Usage(tts_characters=7, complete=False)
    assert ws.closed and len(commits(ws)) == 1


async def test_audio_progress_excludes_consumer_backpressure(adapter, monkeypatch):
    service, sockets = adapter
    usage = Usage()
    now = 0
    monkeypatch.setattr(p, "_clock", lambda: now)
    async with service.speaker(usage) as speak:
        (ws,) = sockets
        ws.push("response.audio.delta", response_id="a", delta="AQI=")
        ws.audio("a", characters=3)
        recv = ws.recv

        async def slow():
            nonlocal now
            now += 10
            return await recv()

        ws.recv = slow
        async for chunk in speak("慢播放"):
            assert chunk == b"\x01\x02"
            now += 15
    assert now == 60 and usage == Usage(tts_characters=3)
