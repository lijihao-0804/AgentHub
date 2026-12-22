"""Check the opt-in route with real requests, not the presentation regex alone."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import lesson_task
from apps.api.coach_presentation import plan_presentation


def _plan(text, **kw):
    turn = CoachTurn(input_text=text, presentation="interactive-v1", client_token="a" * 32, **kw)
    return plan_presentation(turn, lesson=lesson_task(turn))


@pytest.mark.parametrize(
    "text",
    [
        "请勿提供任何交互式动画",
        "只提供文字",
        "别放任何播放器",
        "我只想要文字",
        "不用展示卡片，简单解释一下",
        "请用一句话解释动画中的状态",
        "No widget please",
        "Text-only",
        "Without any charts",
        "先演示的方案取消，别给我配图",
        "只用文字说怎么画一个图",
        "只输出纯文本",
        "请别画图，只给代码",
    ],
)
def test_text_only_is_a_veto(text):
    assert _plan(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "不要默认动画，改用 [5,0,9] 演示移动零",
        "别只给文字，画出步骤图",
        "用一句话解释，再画一个柱状图，甲7乙3",
        "请用柱图展示西岸14、南岛0、北林-5，用一句话解释。",
        "请用一句话解释后演示第70题",
        "我有一道题，给我演示下二分查找",
        "不要给我答案，先展示第70题的动画",
        "我想看无向图的遍历过程",
    ],
)
def test_prose_length_or_rejection_of_default_does_not_disable_a_view(text):
    assert _plan(text) is not None


def test_demo_has_a_single_stop_point_for_both_channels():
    plan = _plan("用第70题的动画带我手推", study_mode="hint", teaching_step="demo")
    assert plan and plan.view_problem_id == 70
    assert "正文和动态帧都停在" in plan.model_task
    assert "正文和动态帧都停在" not in _plan("演示第70题").model_task


def test_explicit_switch_chooses_the_destination_only():
    assert _plan("从第1题切到第15题，放原题动画").view_problem_id == 15
    assert _plan("从#1切换到#15，放原题动画").view_problem_id == 15
    assert _plan("对比第1题和第15题") is None
    assert _plan("第1题不切换到第15题") is None
    assert _plan("第1题切到第15题，放原题动画", page_context={"problem_id": 1}) is None
