"""User constraints at the Coach route, before any model or persistence call."""

import re

import pytest

from apps.api.coach_presentation import _DETAIL, _EXPLAIN
from tests.unit.test_coach_v1_material import route as route

pytestmark = pytest.mark.asyncio


async def _request(route, text, *, presentation="interactive-v1"):
    fields = {"presentation": presentation} if presentation is not None else {}
    await route.send(input_text=text, **fields)
    route.reserve.assert_awaited_once()
    route.submit.assert_awaited_once()
    sent = route.submit.await_args.kwargs
    assert sent["input_text"] == text
    assert not sent["material_text"]
    task = sent["model_task"] or sent["input_text"]
    assert task.count(text) == 1
    # Only inspect instructions added by the site, never words in the user's quote.
    return sent, task.replace(text, "")


@pytest.mark.parametrize(
    "text",
    [
        "最多二十个字，为什么雪是白色的？",
        "请用不超过30个字解释什么是幂等。",
        "30字以内，解释线程池的工作机制。",
    ],
)
async def test_character_limit_is_not_an_optimization_problem(route, text):
    _, added = await _request(route, text)
    assert _DETAIL not in added
    assert not re.search(r"求最优|核验整数可行性|排除更优解", added)


@pytest.mark.parametrize("presentation", [None, "interactive-v1"])
@pytest.mark.parametrize(
    "ending",
    ["请举一例。", "请用实例说明。", "打个比方。", "能不能详细说说？", "请详细解释。"],
)
async def test_explicit_expansion_is_not_cut_off_after_the_cause(route, ending, presentation):
    sent, added = await _request(route, "为什么水会结冰？" + ending, presentation=presentation)
    assert not re.search(r"说清原因就结束|不另举|不追加例子", added)
    if "详细" in ending:
        assert not sent["prefer_immediate_text"]


@pytest.mark.parametrize(
    "text",
    [
        "我今天特别累，别给我建议，就想聊聊。",
        "不要读取我的学习记录，也不要给建议，就陪我聊几句。",
        "不要给我画像，也别给我建议，我今天挺累的。",
    ],
)
async def test_listening_does_not_turn_into_advice_or_a_profile(route, text):
    sent, added = await _request(route, text)
    assert not sent["presentation_choices"] and sent["redact_interactive"]
    assert not re.search(r"给具体可行的建议|以下为核对资料|learning_facts", added)


@pytest.mark.parametrize(
    "text",
    [
        "帮我把“为什么这么晚”改得委婉一点。",
        "帮我写一条短信，礼貌地告诉朋友我会迟到十分钟。",
        "请原样复述：今日晴。",
        "请原样复述「为什么会起雾」，不要解释。",
        "请复述以下原话：「详细解释一下线程池」。",
    ],
)
async def test_writing_and_repetition_do_not_answer_quoted_questions(route, text):
    sent, added = await _request(route, text)
    assert not sent["presentation_choices"] and sent["redact_interactive"]
    assert _DETAIL not in added and _EXPLAIN not in added
    assert "以下为核对资料" not in added


@pytest.mark.parametrize("text", ["你好呀", "最近怎么样呀？", "你好，聊聊吧。"])
async def test_plain_small_talk_does_not_invite_a_lesson(route, text):
    sent, added = await _request(route, text)
    assert not sent["presentation_choices"] and sent["redact_interactive"]
    assert _DETAIL not in added and _EXPLAIN not in added
