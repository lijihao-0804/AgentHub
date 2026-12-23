"""Development prompts through the real route, with no storage or model calls."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import (
    _ACCURACY,
    _BRIEF,
    _DETAIL,
    _EXPLAIN,
    _standalone_prose,
    requires_deep_answer,
)
from tests.unit.test_coach_v1_material import BASE, route

__all__ = ["route"]


async def _submit(route, text, presentation="interactive-v1", **fields):
    if presentation:
        fields["presentation"] = presentation
    await route.send(input_text=text, **fields)
    route.reserve.assert_awaited_once()
    route.submit.assert_awaited_once()
    sent = route.submit.await_args.kwargs
    reserved = route.reserve.await_args.kwargs
    assert sent["client_token"] == reserved["client_token"] == BASE["client_token"]
    assert sent["input_text"] == text
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "请简短解释什么是线程池。",
        "请用一句话解释为什么需要索引。",
        "线程池为什么需要队列？限３０字。",
        "请详细解释数据库索引，但只用两句话回答。",
        "只给结果，最少需要多少次比较？",
    ],
)
async def test_explicit_limits_take_precedence(route, text):
    task = (await _submit(route, text))["model_task"]
    assert _BRIEF in task and _EXPLAIN not in task and _DETAIL not in task
    assert task.count(text) == task.count(_ACCURACY) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["什么是互斥锁？", "为什么线程池需要限制并发？"])
async def test_no_default_sentence_cap_on_fast_explanations(route, text):
    sent = await _submit(route, text)
    assert sent["prefer_immediate_text"] and not sent["presentation_choices"]
    assert sent["redact_interactive"]
    task = sent["model_task"]
    assert task.count(text) == task.count(_ACCURACY) == 1
    assert "一两句话" not in task and _BRIEF not in task
    assert "先直接回答" in task and "机制和适用边界" in task
    assert "必要时举例" in task and "遵守用户明确的篇幅要求" in task


@pytest.mark.asyncio
@pytest.mark.parametrize("presentation", [None, "interactive-v1", "teaching-v1"])
async def test_decision_only_checks_premise_without_inviting_examples(route, presentation):
    text = "已提交打印请求就一定已经打印成功了吗？"
    task = (await _submit(route, text, presentation))["model_task"]
    assert "决定性依据即止" in task and "满足全部前提" in task
    assert _DETAIL not in task and _EXPLAIN not in task


_NUMERIC = "某车间有七个工位，每批至少两个工位同时工作，最多能同时开多少批？"
_ANALYSIS = (
    "有两条生产线共用同一套装卸设备，设备每次只能处理一批物料。"
    "甲线可以暂存半成品，乙线必须等上一次装卸完成，"
    "两条线都没有承诺最晚完成时间。\n"
    "请深入分析增加工位是否必然提高吞吐量，并给出反例。"
)


async def _standalone_task(route, text):
    # Advertising interactive-v1 does not itself request a diagram.
    sent = await _submit(route, text)
    assert sent["presentation_choices"] == () and sent["redact_interactive"]
    assert sent["requested_view"] is None and sent["view_problem_id"] is None
    assert not sent["prefer_immediate_text"] and not sent["prefer_balanced_text"]
    task = sent["model_task"]
    assert task.count(text) == task.count(_ACCURACY) == 1
    assert "[[ui:" not in task and "show_animation" not in task
    return task


@pytest.mark.asyncio
async def test_numeric_feasibility_not_a_generic_verdict(route):
    task = await _standalone_task(route, _NUMERIC)
    assert "整数可行性" in task and "端点可达性" in task


@pytest.mark.asyncio
async def test_long_analysis_keeps_normal_route_and_receipt(route):
    turn = CoachTurn(**(BASE | {"input_text": _ANALYSIS}))
    assert not _standalone_prose(turn) and requires_deep_answer(turn)
    task = await _standalone_task(route, _ANALYSIS)
    assert _DETAIL in task and "满足全部前提的反例" in task


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [_NUMERIC, _ANALYSIS])
async def test_explicit_diagram_for_same_question_keeps_renderer(route, question):
    text = question + "请用图解演示。"
    sent = await _submit(route, text)
    assert not sent["redact_interactive"] and not sent["prefer_immediate_text"]
    assert sent["presentation_choices"] == ("interactive_v1",)
    task = sent["model_task"]
    assert "[[ui:" in task and task.count(text) == 1


@pytest.mark.parametrize(
    ("text", "deep"),
    [
        ("请详细解释事务隔离。", True),
        ("只用一句话证明这个结论。", True),
        ("事务是否必然成功？请给出一个反例。", True),
        ("什么是深度学习？", False),
        ("为什么数据库需要索引？不要详细解释。", False),
        ("老师说“请详细解释事务”，我只问是否需要回答。", False),
        ("解释一下“给出反例”是什么意思。", False),
        ("只用文字解释数据库事务。", False),
    ],
)
def test_analysis_veto_is_independent_of_length(text, deep):
    turn = CoachTurn(**(BASE | {"input_text": text}))
    assert requires_deep_answer(turn) is deep
    assert not requires_deep_answer(turn.model_copy(update={"study_mode": "review"}))
    assert not requires_deep_answer(turn.model_copy(update={"page_context": object()}))


@pytest.mark.asyncio
async def test_explicit_animation_stays_with_renderer(route):
    sent = await _submit(route, "请详细解释并用动画演示队列操作。")
    assert sent["presentation_choices"] == ("interactive_v1",)
    assert _ACCURACY not in sent["model_task"]
