"""Turn-local synthetic streams. No network, provider credentials or recorded speech."""

import asyncio
from contextlib import aclosing

import pytest

from packages.voice import duplex, foreground
from packages.voice.contracts import TurnStats, VoiceError

QUESTION = "花瓣越多，香气就一定越浓吗？举个反例。"
OPENING = "先看花瓣。"


class Front:
    def __init__(self):
        self.calls = 0
        self.release = asyncio.Event()
        self.closed = asyncio.Event()

    async def generate(self, messages, *, purpose, max_tokens, usage):
        assert purpose == "foreground" and max_tokens == 80
        self.calls += 1
        try:
            yield OPENING
            await self.release.wait()
            usage.foreground_out = 5
        finally:
            self.closed.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "review"),
    [
        (QUESTION, True),
        ("术语没听清，像是花瓣。能举个反例吗？", None),
        ("花瓣，口误了，应该是花蕊。举个反例。", None),
    ],
)
async def test_uncertain_object_bypasses_optional_call(text, review):
    front = Front()
    stats = TurnStats(recognition_review=review)

    async def expert():
        await asyncio.sleep(0)
        yield "请确认这个词。"

    async with aclosing(expert()) as stream:
        parts = duplex.relay(front, text, stream, stats, lambda _: None, enabled=True)
        assert [part async for part in parts] == [(False, "请确认这个词。")]
    assert not front.calls and not stats.foreground_called and stats.usage.complete
    if review is None:
        assert not foreground.accept(text, OPENING)


@pytest.mark.parametrize(
    ("text", "candidate"),
    [
        ("别分析花瓣，改用花蕊数量比较平均数。", OPENING),
        ("花瓣不一定增加，为什么？", "先看花瓣不。"),
        ("花瓣先增加后减少，能反推上界吗？", "先看花瓣先增加。"),
        ("非对称分布下能反推均值吗？", "先看对称分布。"),
        ("非 对称分布下能反推均值吗？", "先看对称分布。"),
        ("在未授权访问中，能推断调用者吗？", "先看授权访问。"),
    ],
)
def test_no_rejected_subject_or_partial_predicate(text, candidate):
    assert not foreground.accept(text, candidate)


def test_preserves_polarity_and_independent_positive_mention():
    assert foreground.accept("非对称分布能反推均值吗？", "先看非对称分布。")
    assert foreground.accept("非对称分布和对称分布能互推吗？", "先看对称分布。")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("我们从花瓣说起。", ""),
        ("我们先看花瓣。", ""),
        ("先看看花瓣。", ""),
        ("先看花瓣，试找反例。", ""),
        ("先看花瓣不够。", "先看花瓣不够。"),
        ("先看花瓣的变化。", "先看花瓣的变化。"),
        ("先看花瓣，不能忽略花蕊。", "先看花瓣，不能忽略花蕊。"),
        ("我们从花瓣说起吗？", "我们从花瓣说起吗？"),
    ],
)
async def test_only_equivalent_whole_opener_is_silent(prefix, expected):
    front = Front()
    stats = TurnStats()
    gate = asyncio.Event()
    tail = "不一定。"

    async def expert():
        await gate.wait()
        for char in prefix + tail:
            yield char

    async with asyncio.timeout(2), aclosing(expert()) as stream:
        parts = duplex.relay(front, QUESTION, stream, stats, lambda _: None, enabled=True)
        async with aclosing(parts):
            assert await anext(parts) == (True, "先看花瓣，试找反例。")
            gate.set()
            assert "".join([chunk async for _, chunk in parts]) == expected + tail
    assert front.calls == 1 and front.closed.is_set() and not stats.usage.complete


@pytest.mark.asyncio
async def test_expert_continues_without_waiting_for_receipt_or_sentence_end():
    front = Front()
    stats = TurnStats()
    gate, finish = asyncio.Event(), asyncio.Event()

    async def expert():
        await gate.wait()
        yield "我们先看"
        yield "另一种"
        await finish.wait()
        yield "情况。"

    async with asyncio.timeout(2), aclosing(expert()) as stream:
        parts = duplex.relay(front, QUESTION, stream, stats, lambda _: None, enabled=True)
        async with aclosing(parts):
            assert (await anext(parts))[0]
            gate.set()
            seen = ""
            while seen != "我们先看另一种":
                intro, piece = await anext(parts)
                assert not intro
                seen += piece
            front.release.set()
            await front.closed.wait()
            finish.set()
            assert [part async for part in parts] == [(False, "情况。")]
    assert front.calls == 1 and stats.usage.foreground_out == 5 and stats.usage.complete


@pytest.mark.asyncio
async def test_revocation_precedes_first_dispatch():
    front = Front()
    revoked = asyncio.Event()
    revoked.set()

    async def expert():
        yield "晚到。"

    async with aclosing(expert()) as stream:
        parts = duplex.relay(
            front, QUESTION, stream, TurnStats(), lambda _: None, enabled=True, revoked=revoked
        )
        async with aclosing(parts):
            with pytest.raises(VoiceError, match="revoked"):
                await anext(parts)
    assert not front.calls


@pytest.mark.asyncio
async def test_revocation_after_opener_does_not_wait_for_stalled_expert():
    front = Front()
    revoked, closed = asyncio.Event(), asyncio.Event()

    async def expert():
        try:
            await asyncio.Event().wait()
            yield "晚到。"
        finally:
            closed.set()

    async with asyncio.timeout(2), aclosing(expert()) as stream:
        parts = duplex.relay(
            front, QUESTION, stream, TurnStats(), lambda _: None, enabled=True, revoked=revoked
        )
        async with aclosing(parts):
            assert (await anext(parts))[0]
            revoked.set()
            with pytest.raises(VoiceError, match="revoked"):
                await anext(parts)
    assert closed.is_set() and front.closed.is_set()


@pytest.mark.asyncio
async def test_cancel_during_pause_never_releases_swallowed_cancel_or_buffered_prefix():
    front = Front()
    front.release.set()
    stats = TurnStats()
    gate, paused, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def expert():
        try:
            await gate.wait()
            yield "先看花"
            paused.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                yield "蕊。"
        finally:
            closed.set()

    async with asyncio.timeout(2), aclosing(expert()) as stream:
        parts = duplex.relay(front, QUESTION, stream, stats, lambda _: None, enabled=True)
        async with aclosing(parts):
            assert (await anext(parts))[0]
            gate.set()
            reading = asyncio.create_task(anext(parts))
            await paused.wait()
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
    assert closed.is_set() and front.closed.is_set() and not stats.usage.complete
