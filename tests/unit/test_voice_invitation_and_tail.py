"""Spoken intent precedence and bounded, non-replaying speech batches."""

import asyncio

import pytest

from packages.voice import policy
from tests.unit.test_voice_runtime import Stub


@pytest.mark.parametrize(
    ("utterance", "mode"),
    [
        (
            "我负责仓库拣货，想请你当面试官，针对我如何盘点，向我追问一个具体问题，问完等我答。",
            "project",
        ),
        ("我之前参与展会布置，请你围绕我怎么验收灯光，向我提问一个问题。", "project"),
        ("你当面试官，请给我出一道数据库题，先别给提示或答案。", "interview"),
        ("给我一道跨域题，不用提供参考答案和点评。", "interview"),
        ("你当面试官，出一道网络题，别给提示，直接告诉我答案。", "answer"),
        ("怎么让面试官围绕我如何管理仓库向我追问一个问题？", "answer"),
        ("请翻译：你当面试官，围绕我怎么做验收向我追问一个问题。", "answer"),
        ("请不要当面试官，怎么验证盘点结果？", "answer"),
        ("我做过播客剪辑，请你当面试官，就我当时怎么处理噪声追问一个问题，等我回答。", "project"),
        (
            "你来当面试官，就退款重试和补偿的区别，给我出一道线上故障题，别给提示和答案。",
            "interview",
        ),
        ("请你当面试官，问我怎么判断两个对象相等，不要给提示。", "interview"),
        ("你当面试官，别给我出一道又一道题，直接回答。", "answer"),
        ("如何让你当面试官考我？", "answer"),
        ("同事说你当面试官，给我出一道题，这句话怎么翻译？", "answer"),
    ],
)
def test_match_role_and_exclusions(utterance, mode):
    for previous in ("", "请问你负责什么？"):
        assert policy.interview_mode(utterance, previous) == mode


@pytest.mark.asyncio
async def test_all_checked_clauses_behind_a_busy_speaker_form_one_tail():
    stream = Stub("请说明如何处理消息")
    head = "先检查。"
    rest = "按到达顺序核对每一个编号。" * 6
    generated = asyncio.Event()
    speak = stream.speak

    async def generate(*args, **kwargs):
        yield head
        await stream.delivered.wait()
        yield rest
        generated.set()

    async def hold_first(text):
        async for block in speak(text):
            yield block
        if text == head:
            await asyncio.wait_for(generated.wait(), 1)

    stream.generate = generate
    stream.speak = hold_first
    assert await stream.run() == head + rest
    assert stream.spoken == [head, rest]
    assert stream.stats.tts_started == stream.stats.tts_finished == 2
    assert stream.stats.script_matched
