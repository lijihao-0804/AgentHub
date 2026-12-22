"""Additional development cases for ambiguous references and scalar examples."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import profile_task
from apps.api.coach_presentation import plan_presentation
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]


def _plan(text, **fields):
    return plan_presentation(
        CoachTurn(input_text=text, client_token="1" * 32, presentation="teaching-v1", **fields)
    )


@pytest.mark.parametrize(
    "label",
    [
        "#-146",
        "第-1题",
        "题号：-3",
        "第零题",
        "#1.5",
        "第1.3题",
        "第1.0题",
        "LC−704",
        "#+1",
        "第0题",
        "第3、20题",
        "第146 和 704题",
        "第146题、704",
        "exercise 42",
        "题目999",
        "题号为-1",
        "第一百题",
        "＃３．２",
        "#1, 3",
        "第3题和#1",
        "第1题和 3 题",
    ],
)
def test_bad_labels_never_relax_the_catalog(label):
    assert _plan(f"演示{label}的过程") is None


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("LC146，容量=2 时如何更新，请图解", "lru_cache"),
        ("第704题 target = -5，画出区间", "binary_search"),
        ("第70题 n＝8 时第一阶发生什么？", "dp"),
        ("exercise 3 演示第二次收缩", "sliding_window"),
        ("题目：283 用双指针图解", "array"),
    ],
)
def test_one_public_scalar_is_not_a_source_attachment(text, kind):
    assert _plan(text).choices == (kind,)


@pytest.mark.parametrize(
    "text",
    [
        "我的代码，容量=2",
        "演示 nums = [1,2]",
        "target=1; x=4",
        "target=1+2",
        "n=1\nwhile (n>0) n--",
        "当前选区 target=1",
        "只要文字，容量=2",
        "n=2.5",
    ],
)
def test_scalars_do_not_relax_code_or_privacy_gates(text):
    assert _plan(text) is None


def test_learner_facing_profile_uses_natural_labels():
    task = profile_task("帮我看近况", {"profile": {}})
    assert "字段名" in task and "中文" in task


@pytest.mark.parametrize("word", ["{()}", "({)}", "}{", "[]{[}"])
def test_bracket_data_can_be_invalid_and_still_be_illustrated(word):
    plan = _plan(f"第20题：演示括号串 {word} 逐个入栈出栈")
    assert plan.choices == ("stack_queue",)
    assert word in plan.model_task


@pytest.mark.parametrize(
    "text",
    [
        "演示括号匹配 f(){}",
        "栈 push({key: 2})",
        "检查代码：stack = {}",
        "演示 []{}，不用图",
    ],
)
def test_bracket_example_does_not_reopen_code_or_opt_out(text):
    assert _plan(text) is None


@pytest.mark.asyncio
async def test_length_limit_reaches_the_text_only_path(route):
    for prompt in ("请只用一句话说明为什么要保存前驱", "能承接上一轮吗？仅用一句话回答。"):
        await route.send(input_text=prompt, presentation="teaching-v1")
        sent = route.submit.await_args.kwargs
        assert not sent["presentation_choices"] and "结束标点" in sent["model_task"]
        assert sent["input_text"] == prompt and sent["model_task"].count(prompt) == 1
    await route.send(input_text="不要只用一句话回答", presentation="teaching-v1")
    assert route.submit.await_args.kwargs["model_task"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "phrase"),
    [
        ("orient", "本题目标"),
        ("key", "保留的机会"),
        ("demo", "沿用原输入"),
        ("feedback", "分别核对"),
        ("transfer", "保留全部条件"),
    ],
)
async def test_stage_uses_supplied_constraints_without_advancing(route, step, phrase):
    await route.send(study_mode="hint", teaching_step=step)
    task = route.submit.await_args.kwargs["model_task"]
    assert phrase in task and "不提供完整解法" in task


@pytest.mark.asyncio
async def test_attempt_can_request_a_task_without_solution_specific_checks(route):
    await route.send(
        input_text="请给一道只需要自己尝试的排列题，只布置任务。",
        study_mode="hint",
        teaching_step="attempt",
    )
    sent = route.submit.await_args.kwargs
    assert "省略自检" in sent["model_task"] and "不能暗示" in sent["model_task"]
    assert not sent["presentation_choices"]


def test_position_walkthrough_uses_explicit_bounds_without_alignment():
    plan = _plan("用图解展示有序数组每次丢弃的区间")
    assert "带下标" in plan.model_task and "长度须逐行一致" in plan.model_task
