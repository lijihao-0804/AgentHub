"""Model-to-model handoff with deterministic barriers, simulated providers only."""

import asyncio
import json
from contextlib import aclosing

import pytest

from packages.voice import duplex, foreground, policy
from packages.voice.contracts import TurnStats, VoiceError

Q = "平均响应时间二十毫秒能保证所有请求都不超时吗？举个反例。"
LINE = "先看平均响应时间与单个响应时间的关系。"
DATA = json.dumps({"short": "先看数据库。", "line": LINE}, ensure_ascii=False)


class Front:
    def __init__(self, reply=DATA, *, blocked=False):
        self.ready = asyncio.Event()
        self.go = asyncio.Event()
        self.closed = asyncio.Event()
        self.reply = reply
        self.calls = []
        if not blocked:
            self.go.set()

    async def generate(self, messages, *, purpose, max_tokens, usage):
        assert purpose == "foreground" and max_tokens == 80
        self.calls.append(messages)
        try:
            self.ready.set()
            await self.go.wait()
            if isinstance(self.reply, Exception):
                raise self.reply
            usage.foreground_in += 42
            usage.foreground_out += 9
            yield self.reply[:4]
            yield self.reply[4:]
        finally:
            self.closed.set()


async def collect(f, expert, stats, *, question=Q, enabled=True):
    async with asyncio.timeout(2), aclosing(expert):
        stream = duplex.relay(f, question, expert, stats, lambda _: None, enabled=enabled)
        return [item async for item in stream]


@pytest.mark.asyncio
async def test_foreground_uses_current_topic_without_leaking_expert_or_other_turn():
    async def turn(question, line):
        f = Front(line)
        stats = TurnStats()

        async def answer():
            await f.closed.wait()
            await release.wait()
            yield "结论。"

        release = asyncio.Event()
        async with asyncio.timeout(2), aclosing(answer()) as expert:
            async with aclosing(
                duplex.relay(f, question, expert, stats, lambda _: None, enabled=True)
            ) as parts:
                opening, phrase = await anext(parts)
                assert opening
                release.set()
                assert [x async for x in parts] == [(False, "结论。")]
        assert f.calls == [foreground.messages(question)]
        assert stats.usage.foreground_in == 42 and stats.usage.foreground_out == 9
        return phrase

    assert await asyncio.gather(turn(Q, DATA), turn("给个缓存的反例", "先看缓存的条件。")) == [
        LINE,
        "先看缓存的条件。",
    ]


@pytest.mark.asyncio
async def test_fast_expert_cancels_late_opening_without_waiting_for_final_receipt():
    f = Front(blocked=True)
    stats = TurnStats()

    async def answer():
        await f.ready.wait()
        yield "答"
        yield "完"

    assert await collect(f, answer(), stats) == [(False, "答"), (False, "完")]
    assert f.closed.is_set() and not stats.usage.complete


@pytest.mark.asyncio
async def test_foreground_timeout_does_not_prevent_the_real_answer(monkeypatch):
    f = Front(blocked=True)
    monkeypatch.setattr(duplex, "_FRONT_DEADLINE", 0.01)
    stats = TurnStats()

    async def answer():
        await f.closed.wait()
        yield "真实结论"

    assert await collect(f, answer(), stats) == [(False, "真实结论")]
    assert not stats.usage.complete


@pytest.mark.asyncio
async def test_late_revocation_stops_an_already_streaming_expert():
    f = Front(VoiceError("revoked"), blocked=True)
    closed = asyncio.Event()

    async def answer():
        try:
            await f.ready.wait()
            yield "已送到"
            f.go.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    with pytest.raises(VoiceError, match="revoked"):
        await collect(f, answer(), TurnStats())
    assert closed.is_set() and f.closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question", ["我叫张小明，请举例", "我的项目，请证明成立", "密码的反例", "不要铺垫，给个反例。"]
)
async def test_no_foreground_for_personal_data_or_direct_reply(question):
    f = Front()

    async def answer():
        yield "回答"

    assert await collect(
        f, answer(), TurnStats(), question=question, enabled=policy.allow_foreground(question)
    ) == [(False, "回答")]
    assert not f.calls


@pytest.mark.asyncio
async def test_greeting_is_spoken_verbatim_and_checked():
    q = "你好，面试前我有点紧张，能不能陪我热身一下？"
    assert duplex.conversation(q)
    assert not duplex.conversation(q + "解释线程池。")
    phrase = "试着慢慢吸气——呼气时说“啊”，现在呢？"
    stats = TurnStats()
    assert await duplex.converse(Front(phrase), q, stats, lambda _: None) == phrase
    assert (
        await duplex.converse(Front("你好呀～想聊什么？"), q, stats, lambda _: None)
        == "你好呀，想聊什么？"
    )
    assert stats.foreground_called and stats.foreground_used and not stats.expert_called
    with pytest.raises(VoiceError):
        await duplex.converse(Front("肯定能通过。"), q, TurnStats(), lambda _: None)


@pytest.mark.parametrize(
    "candidate",
    [
        DATA.replace("单个响应时间", "数据库"),
        DATA.replace("单个响应时间", "必然正确"),
        DATA.replace("先看", "结论是"),
        DATA.replace("short", "thinking"),
        DATA[:-1],
        DATA.replace('"line"', '"extra":0, "line"'),
        DATA.replace("平均响应时间", "未来收入", 1),
    ],
)
def test_json_annotations_are_never_spoken_or_trusted(candidate):
    assert not foreground.accept(Q, candidate)


def test_second_proposal_is_grounded_separately_and_only_one_line_can_be_spoken():
    short = "从平均响应时间说起。"
    data = json.dumps({"short": short, "line": "先看一个不在原题的凭据。"}, ensure_ascii=False)
    assert foreground.accept(Q, data) == short
    assert foreground.accept(Q, DATA.replace("数据库", "平均响应时间")) == LINE
    assert not foreground.accept(
        Q, json.dumps({"short": "先看二十毫秒。", "line": "肯定成立。"}, ensure_ascii=False)
    )


@pytest.mark.parametrize("clause", ["只要服务扩容就会更快吗", "只要命中更多就一定更省时吗"])
def test_logical_condition_is_not_a_request_to_skip_the_foreground(clause):
    q = clause + "，举个反例"
    assert policy.needs_reasoning(q)
    assert policy.allow_foreground(q)
    for terse in ["只要答案", "只要结论", "只要一个反例", "直接回答"]:
        assert not policy.allow_foreground(q + "，" + terse)
