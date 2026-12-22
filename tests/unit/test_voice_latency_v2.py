"""Local streaming contracts. Event ordering, not elapsed provider time, is the oracle."""

import asyncio

import pytest

from packages.voice import runtime
from packages.voice.contracts import MAX_SPEECH_CHARS, VoiceError
from tests.unit.test_voice_runtime import PCM, Stub


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "lookahead", "rest"),
    [
        ("不一定。", "", "需要先看输入是否有序。"),
        ("不能。", "", "必须验证授权。"),
        ("先验证业务编号，", "", "随后再写入结果。"),
        ("我们先根据客户端提供的业务编号查询原始记录", "然后", "核对本次请求的参数。"),
        ("The operation failed.", " N", "ever retry it blindly."),
    ],
)
@pytest.mark.parametrize("chunk", [1, 100])
async def test_first_pcm_before_the_model_can_finish(first, lookahead, rest, chunk):
    stream = Stub("请解释如何防止重复提交")

    async def generate(*args, **kwargs):
        head = first + lookahead
        for start in range(0, len(head), chunk):
            yield head[start : start + chunk]
        # The model cannot finish unless the first commit is already audible.
        await stream.delivered.wait()
        assert stream.spoken == [first]
        yield rest

    stream.generate = generate
    answer = await stream.run()
    assert answer == first + lookahead + rest == "".join(stream.spoken)
    assert stream.stats.script_matched and stream.stats.expert_called
    assert (
        stream.stats.timings["expert_first_token_ms"] <= stream.stats.timings["tts_first_audio_ms"]
    )


@pytest.mark.asyncio
async def test_later_completed_clause_does_not_wait_for_end_of_stream():
    stream = Stub("请解释如何处理消息")
    first = "先读取。"
    second = "在数据到齐后逐条检查长度。"
    tail = "末段留待下次。"
    second_pcm = asyncio.Event()
    emit = stream.emit

    async def observe(event):
        await emit(event)
        if event == PCM and len(stream.spoken) == 2:
            second_pcm.set()

    async def generate(*args, **kwargs):
        yield first + second
        await second_pcm.wait()
        yield tail

    stream.generate = generate
    stream.emit = observe
    assert await stream.run() == first + second + tail
    assert stream.spoken == [first, second, tail]


@pytest.mark.parametrize(
    "text",
    [
        "这件事并不是说一定不能，必须先检查原因。",
        "如果数据还没有全部到齐，就先保留剩余部分。",
        "读已提交隔离级别下，不会发生脏读。",
        "EXPLAIN ANALYZE 只会生成执行计划，不会实际执行查询。",
        "版本是 3.12.1，端口为 1,024，平均延迟为 0.25 毫秒。",
        "需要调用 java.lang.String.format(x, y) 并检查返回值。",
        "不要把“前半句，后半句。”当成两个结果。",
        "先处理（甲，乙，丙，然后是丁）再提交。",
        "测试 U.S. Eastern Time 和 Dr. Chen 的示例。",
        "Check the value of 3.14 and do not split it here。",
        "这是一段足够长但没有任何自然分句位置的中文内容不应该按字数截断。",
    ],
)
def test_never_release_an_incomplete_unit_on_any_token_boundary(text):
    for i in range(1, len(text)):
        assert runtime._boundary(text[:i], True) == 0
    assert runtime._boundary(text, True) == len(text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "wrong", "correction"),
    [
        ("读已提交会脏读吗", "读已提交隔离级别下，仍然会发生脏读。", "禁止脏读"),
        ("TCP 是否保留消息边界", "TCP 保留消息边界，所以无需分帧。", "不保留消息边界"),
        ("TCP 有消息边界吗", "TCP 协议本身能保留消息边界，接收端无需拆包。", "不保留消息边界"),
        ("如何使用执行计划", "EXPLAIN ANALYZE 只会生成计划，不会实际执行查询。", "实际执行"),
    ],
)
async def test_only_guarded_replacement_is_visible_and_billed_stream_drains(
    question, wrong, correction
):
    stream = Stub(question)
    drained = []

    async def generate(*args, **kwargs):
        for char in wrong:
            yield char
        yield "错误推论。"
        drained.append(True)

    stream.generate = generate
    answer = await stream.run()
    assert drained and stream.stats.fact_corrected
    assert correction in answer and stream.spoken == [answer]
    assert [e["text"] for e in stream.events if isinstance(e, dict) and e["type"] == "answer"] == [
        answer
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "TCP 保留消息边界，这个说法不成立。",
        "TCP 协议本身能保留消息边界，这个说法是错误的。",
        "TCP preserves message boundaries. That's false.",
    ],
)
async def test_do_not_correct_a_refutation_at_a_provisional_pause(text):
    stream = Stub("TCP 如何处理消息边界？")

    async def generate(*args, **kwargs):
        for char in text:
            yield char

    stream.generate = generate
    assert await stream.run() == text
    assert not stream.stats.fact_corrected and stream.spoken == [text]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "code"),
    [("先验证\x00。", "invalid_voice_text"), ("否。" + "甲" * MAX_SPEECH_CHARS, "speech_limit")],
)
async def test_validation_precedes_even_a_short_commit(payload, code):
    stream = Stub("如何验证结果")

    async def generate(*args, **kwargs):
        yield payload

    stream.generate = generate
    with pytest.raises(VoiceError, match=code):
        await stream.run()
    assert not stream.spoken and stream.closed and len(stream.events) == 1


@pytest.mark.asyncio
async def test_cancel_after_early_audio_closes_suspended_model_and_speaker():
    stream = Stub("如何恢复数据")

    async def generate(*args, **kwargs):
        try:
            yield "不能。"
            await asyncio.Event().wait()
        finally:
            stream.finished = True

    stream.generate = generate
    task = asyncio.create_task(stream.run())
    try:
        await asyncio.wait_for(stream.delivered.wait(), 1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stream.closed and stream.finished
    assert stream.spoken == ["不能。"] and stream.stats.script_matched is None


@pytest.mark.asyncio
async def test_short_clauses_do_not_spawn_unbounded_tts_requests():
    stream = Stub("请说明如何防止重复提交")
    original = "先检查是否有对应的业务记录。" * 18

    async def generate(*args, **kwargs):
        for char in original:
            yield char

    stream.generate = generate
    assert await stream.run() == original == "".join(stream.spoken)
    # The first phrase remains immediate. Adjacent queued phrases may now
    # share a commit when the speaker is busy playing an earlier phrase.
    assert stream.spoken[0] == "先检查是否有对应的业务记录。"
    assert 1 < len(stream.spoken) <= 8
