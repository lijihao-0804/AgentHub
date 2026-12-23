"""Real asyncio floor arbitration. All inputs, streams and receipts are synthetic."""

import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace

import pytest

from packages.voice import duplex, foreground, profile
from packages.voice.contracts import TurnStats, Usage, VoiceError
from tests.unit import test_voice_transport as route

lab = route.lab

Q = "航班准点率和平均延误时间有什么关系？请举一个反例。"
LINE = "先看准点率的统计口径。"


def test_socket_pcm_before_usage_and_expert_then_one_metered_handoff(lab):
    lab.provider.text = Q
    lab.provider.answer = "仅凭准点率无法确定平均延误时间。"
    release = asyncio.Event()
    billed = asyncio.Event()

    async def generate(messages, *, purpose, max_tokens, usage):
        lab.provider.calls.append(purpose)
        if purpose == "foreground":
            assert max_tokens == 80
            yield LINE[:-1]
            yield "。"
            await release.wait()
            usage.foreground_in, usage.foreground_out = 90, 8
            billed.set()
        else:
            assert purpose == "reasoning" and max_tokens == 2048
            async with asyncio.timeout(3):
                await billed.wait()
            yield LINE[:3]
            yield LINE[3:] + lab.provider.answer
            usage.expert_in, usage.expert_out = 150, 24

    lab.provider.generate = generate
    with lab.open() as ws:
        route.start(ws)
        assert route.until(ws, "answer")["text"] == LINE
        route.until(ws, "pcm")
        assert not billed.is_set()
        ws.portal.call(release.set)
        assert route.until(ws, "done")["text"] == LINE + lab.provider.answer
    receipt = route.result(lab, "SUCCEEDED")
    m = receipt["metrics"]
    assert m["foreground_used"] and m["usage_complete"] and receipt["estimated_cny"] > 0
    assert m["foreground_ready_ms"] <= m["server_audio_ms"] < m["expert_audio_ms"]
    assert m["tts_characters"] == 2 * len(LINE + lab.provider.answer)
    assert lab.provider.calls.count("foreground") == lab.provider.calls.count("reasoning") == 1


class Streams:
    def __init__(self):
        self.speak = asyncio.Event()
        self.reply = asyncio.Event()
        self.receipt = asyncio.Event()
        self.finish = asyncio.Event()
        self.closed = asyncio.Event()
        self.expert_closed = asyncio.Event()
        self.started = asyncio.Event()
        self.marks = []
        self.calls = []
        self.revoked = False
        self.tokens = list(LINE)
        self.answer = ["无法推出。"]
        self.stats = TurnStats(usage=Usage(asr_seconds=1, tts_characters=20))

    async def generate(self, messages, *, purpose, max_tokens, usage):
        assert purpose == "foreground" and max_tokens == 80
        assert [m["role"] for m in messages] == ["system", "user"]
        assert json.loads(messages[1]["content"]) == {"question": Q}
        self.calls.append(purpose)
        self.started.set()
        try:
            await self.speak.wait()
            for token in self.tokens:
                yield token
            await self.receipt.wait()
            if self.revoked:
                raise VoiceError("revoked")
            usage.foreground_in, usage.foreground_out = 90, 8
        finally:
            self.closed.set()

    async def expert(self):
        try:
            await self.reply.wait()
            for part in self.answer:
                yield part
            await self.finish.wait()
            self.stats.usage.expert_in, self.stats.usage.expert_out = 150, 24
        finally:
            self.expert_closed.set()

    @asynccontextmanager
    async def turn(self, question=Q):
        async with asyncio.timeout(2), aclosing(self.expert()) as expert:
            stream = duplex.relay(
                self, question, expert, self.stats, self.marks.append, enabled=True
            )
            async with aclosing(stream):
                yield stream


@pytest.mark.asyncio
async def test_sentence_precedes_both_receipt_and_expert_and_only_one_can_speak():
    s = Streams()
    s.tokens += ["一定成立。"]
    s.answer = ["先看", " 准点率的", "统计口径。无法", "推出。"]
    async with s.turn() as stream:
        s.speak.set()
        assert await anext(stream) == (True, LINE)
        assert s.marks == ["foreground_first_token_ms", "foreground_ready_ms"]
        assert not s.closed.is_set() and not s.stats.usage.foreground_out
        s.reply.set()
        assert await anext(stream) == (False, "无法")
        s.receipt.set()
        await s.closed.wait()
        s.finish.set()
        assert [x async for x in stream] == [(False, "推出。")]
    assert s.calls == ["foreground"] and s.stats.usage.complete
    assert s.stats.usage.foreground_out == 8


@pytest.mark.asyncio
async def test_expert_owns_tie_and_late_billed_line_cannot_interrupt():
    for tied in (False, True):
        s = Streams()
        async with s.turn() as stream:
            s.reply.set()
            if tied:
                s.speak.set()
            assert await anext(stream) == (False, "无法推出。")
            s.speak.set()
            s.receipt.set()
            await s.closed.wait()
            s.finish.set()
            assert not [x async for x in stream]
        cost = profile.estimate(s.stats.usage, classifier=False, expert=True, foreground=True)
        base = replace(s.stats.usage, foreground_in=0, foreground_out=0)
        assert cost > profile.estimate(base, classifier=False, expert=True)
        assert s.calls == ["foreground"]


@pytest.mark.asyncio
async def test_no_receipt_wait_at_expert_eof_or_estimate_for_cancelled_front():
    s = Streams()
    async with s.turn() as stream:
        first = asyncio.create_task(anext(stream))
        await s.started.wait()
        s.reply.set()
        s.finish.set()
        assert await first == (False, "无法推出。")
        assert not [x async for x in stream]
    assert s.closed.is_set() and s.expert_closed.is_set()
    assert not s.stats.usage.complete and not s.receipt.is_set()
    assert profile.estimate(s.stats.usage, classifier=False, expert=True, foreground=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [True, False])
async def test_after_first_sentence_cancel_or_revoke_with_expert_blocked(revoke):
    s = Streams()
    async with s.turn() as stream:
        s.speak.set()
        assert await anext(stream) == (True, LINE)
        next_part = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        if revoke:
            s.revoked = True
            s.receipt.set()
            with pytest.raises(VoiceError, match="revoked"):
                await next_part
        else:
            next_part.cancel()
            with pytest.raises(asyncio.CancelledError):
                await next_part
    assert s.closed.is_set() and s.expert_closed.is_set()
    assert not s.stats.usage.complete


@pytest.mark.asyncio
async def test_shared_prefix_with_different_predicate_kept():
    s = Streams()
    s.answer = ["先看准点率的统计口径", "并不足够。"]
    async with s.turn() as stream:
        s.speak.set()
        s.receipt.set()
        assert await anext(stream) == (True, LINE)
        s.reply.set()
        s.finish.set()
        assert "".join([x async for _, x in stream]) == "".join(s.answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["我的团队", "个人材料", "学习画像", "我负责", "直接回答"])
async def test_defense_even_when_caller_enables_foreground(prefix):
    s = Streams()
    async with s.turn(prefix + "，" + Q) as stream:
        s.reply.set()
        s.finish.set()
        assert [x async for x in stream] == [(False, "无法推出。")]
    assert not s.calls and not s.stats.foreground_called


@pytest.mark.parametrize(
    "line",
    [LINE, "先对照一下准点率和平均延误时间。", "把准点率与平均延误时间分开来看。"],
)
def test_semantic_angles_keep_exact_words(line):
    assert foreground.accept(Q, line) == line


@pytest.mark.parametrize(
    "focus", ["准点率更高", "航班越多越好", "延误超过限度", "延误导致取消", "准点率相等"]
)
def test_even_verbatim_claim_is_not_an_introduction(focus):
    assert not foreground.accept(focus + "吗？", "先看" + focus + "。")


@pytest.mark.parametrize(
    ("question", "line"),
    [
        (
            "如果两个数据集样本均值和方差分别相同，能否据此推出分布相同？举个反例。",
            "样本均值和方差，先分开看。",
        ),
        ("海拔和气压有何关系？", "把海拔与气压放一起看。"),
        ("顾客流量对成交量有何影响？", "顾客流量和成交量，对照着看。"),
        ("谈谈读写一致性的保障机制。", "先看读写一致性的作用。"),
        ("单价与总价如何换算？", "先看单价和总价各自的含义。"),
    ],
)
def test_grounded_natural_comparisons_across_domains(question, line):
    assert foreground.accept(question, line) == line
    assert line not in foreground.messages(question)[0]["content"]


@pytest.mark.parametrize(
    "line",
    [
        "先看票价相同。",
        "先看里程不同。",
        "票价和利润，先分开看。",
        "票价和票价，放一起看。",
        "票价，分开看。",
        "票价与里程，先判断能否推出。",
    ],
)
def test_no_claim_or_ungrounded_comparison(line):
    assert not foreground.accept("里程不同能推出票价相同吗？", line)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["先看不存在的名词。", "好的。", "先看准点率" * 40])
async def test_rejected_or_over_budget_gets_no_replacement_or_retry(invalid):
    s = Streams()
    s.tokens = [invalid]
    s.speak.set()
    s.receipt.set()
    async with s.turn() as stream:
        first = asyncio.create_task(anext(stream))
        await s.closed.wait()
        s.reply.set()
        s.finish.set()
        assert await first == (False, "无法推出。")
        assert not [item async for item in stream]
    assert s.calls == ["foreground"]
    assert s.stats.usage.complete == (len(invalid) <= 160)
