"""State simulation and transport checks using independent synthetic tasks."""

import asyncio

import pytest

from apps.api.voice_service import AuthorizedProvider
from packages.voice import policy
from packages.voice.contracts import VoiceError


@pytest.mark.parametrize(
    "text",
    [
        "我先在浅盘中加入蓝色染料，再滤掉一半，然后加清水，最后是什么颜色？",
        "从左到右标记为甲乙丙。先划去最左一项，剩下的是哪一个？",
        "一个小桶原来装满了，改成连通另一个空桶，最后液面高度是多少？",
        "请用一个量化反例说明，分别是五成和六成，按占比合并后会不会超过六成？",
    ],
)
def test_select_reasoning_by_operations(text):
    assert policy.needs_reasoning(text)
    assert "终态" in policy.expert_messages(text, [])[0]["content"]


@pytest.mark.parametrize(
    "text",
    [
        "先解释缓存，再解释索引。",
        "什么是消息循环？",
        "接着说。",
        "只要提示，先投球再取出，最后有几个？",
    ],
)
def test_no_reasoning_for_a_list_of_lookups(text):
    assert not policy.needs_reasoning(text)


def test_unfamiliar_specific_question_can_skip_classifier():
    assert policy.intent("我把装饰漆均匀涂了一层，下大雨的时候会掉色吗？") == "tech"
    assert policy.intent("那个呢") == "ambiguous"


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["commit", "upstream", "lost"])
async def test_probe_never_dispatches_beyond_window(ending):
    window, stop = asyncio.Event(), asyncio.Event()
    p = AuthorizedProvider(None, None, None, stop, synthesis_window=window)
    calls = []

    async def probe(*, paired):
        calls.append(paired)
        if ending == "commit":
            window.set()
        return ending != "upstream"

    if ending == "lost":
        stop.set()
        with pytest.raises(VoiceError):
            await p._prepare_connections(probe)
        assert not calls
    else:
        async with asyncio.timeout(1):
            await p._prepare_connections(probe)
        assert calls == [True]
