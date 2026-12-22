"""Only ship text and PCM that passed the same preflight."""

import pytest

from tests.unit.test_voice_runtime import Stub


@pytest.mark.asyncio
async def test_split_false_claim_is_never_visible_or_spoken():
    stream = Stub("请解释 TCP 是不是保留消息边界？")
    drained = []

    async def generated(messages, *, purpose, **kwargs):
        if purpose == "classifier":
            yield "1"
            return
        yield "TCP 天然保留"
        yield "消息边界。后面的错误推论也不应继续播报。"
        drained.append(True)

    stream.generate = generated
    answer = await stream.run()
    assert stream.stats.fact_corrected and drained
    assert "不保留消息边界" in answer
    assert [e["text"] for e in stream.events if isinstance(e, dict) and e["type"] == "answer"] == [
        answer
    ]
    assert stream.spoken == [answer] and stream.stats.script_matched


@pytest.mark.asyncio
async def test_correct_frame_explanation_remains_verbatim():
    stream = Stub("TCP 如何处理消息边界？")
    clause = "TCP 不保留消息边界。"
    tail = "请用长度前缀区分消息。"

    async def generated(messages, *, purpose, **kwargs):
        if purpose == "classifier":
            yield "1"
            return
        yield clause
        await stream.delivered.wait()
        yield tail

    stream.generate = generated
    assert await stream.run() == clause + tail
    assert not stream.stats.fact_corrected and stream.spoken == [clause, tail]
