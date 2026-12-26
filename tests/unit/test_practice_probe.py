"""Guards operate on completed rehearsal answers only, before any delivery."""

from uuid import uuid4

import pytest

from packages.agent_runtime.turn_material import TurnMaterial
from packages.core.errors.exceptions import AgentHubError
from packages.core.practice_probe import guard_practice_output


@pytest.mark.parametrize(
    "step, source, draft",
    [
        ("hint", "线程池已有 2 个线程。", "你知道第 5 个任务去哪吗？"),
        ("hint", "消费者退出。", "下一次投递将会写入两次吗？"),
        ("predict", "线程池有一个空位。", "答案是入队，你能解释吗？"),
        ("predict", "消息重投。", "投递２次。你能解释吗？"),
        ("transfer", "消息确认之前退出。", "怎么核对？写入几次？"),
        ("counter", "我认为线程数不变。", "你没有说原因，所以答错了。"),
        ("retry", "更正一下。", "答案是 2。"),
        ("retry", "我想重答上一题。", "已记录成绩。"),
        ("feedback", "我不知道。", "你答错了。"),
        ("feedback", "我认为不用重投。", "未提及这一点，得分八十。"),
    ],
)
def test_unsafe_draft_is_one_unanswered_probe(step, source, draft):
    checked = guard_practice_output(step, source, draft)
    assert checked != draft and checked.count("？") == 1 and checked.endswith("？")
    assert all(word not in checked for word in ("答案", "答错", "成绩", "得分"))


@pytest.mark.parametrize(
    "step, source, accepted",
    [
        ("hint", "线程池当前有 ２ 个线程。", "已有 2 个线程时，应该核实哪个上限？"),
        ("transfer", "换个场景。", "如果打印服务同时收到两份请求，第二份如何处理？"),
        ("retry", "更正上一题，队列已经满了。", "当前排队数与容量相同，这个判断有依据。"),
        ("feedback", "两次写入。", "目前证据不足。事务第一次提交时是否已经写入幂等记录？"),
    ],
)
def test_single_condition_and_grounded_feedback_are_not_rewritten(step, source, accepted):
    assert guard_practice_output(step, source, accepted) == accepted


@pytest.mark.parametrize(
    "change",
    [
        {"practice_step": "unknown"},
        {"practice_step": []},
        {"text": "unrelated"},
        {"presentation_choices": ("interactive_v1",)},
        {"prefer_immediate_text": True},
        {"prefer_balanced_text": True},
    ],
)
def test_guard_cannot_be_used_with_another_turn_mode(change):
    args = {"text": "", "model_task": "一条线索", "practice_step": "hint"} | change
    with pytest.raises(AgentHubError, match="could not be verified"):
        TurnMaterial(uuid4(), **args)
