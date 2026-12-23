"""Standalone causal explanations should not incur widget generation."""

import pytest

from apps.api.coach_presentation import concise_reply, plan_presentation, prefer_immediate_text
from tests.unit.test_coach_plain_v4 import _turn


@pytest.mark.parametrize(
    "question",
    [
        "为什么把线程池的任务队列加大后，用户等到结果的时间反而可能更长？",
        "为什么连接池太大了反而拖累数据库？",
        "服务端为何要限制请求并发量？",
        "HTTP 长连接为啥能减少握手开销？",
        "进程切换开销大是什么原因？",
        "多个消费者竞争同一把互斥锁，吞吐量为什么下降？",
    ],
)
def test_direct_causal_explanation(question):
    turn = _turn(question)
    assert prefer_immediate_text(turn)
    assert plan_presentation(turn) is None
    task = concise_reply(turn)
    assert task.count(question) == 1 and "首句" in task
    for field in (
        "view_event",
        "learning_context",
        "page_context",
        "teaching_step",
        "practice_snapshot",
    ):
        other = turn.model_copy(update={field: object()})
        assert not prefer_immediate_text(other)


@pytest.mark.parametrize(
    "question",
    [
        "数据库为什么会出现幻读，请模拟两个事务",
        "为什么连接池的请求会超时？帮我排查",
        "请用流程图解释线程池为什么有队列",
        "为什么第十题用缓存",
        "并发数是 10 时为什么慢",
        "缓存为什么会替换，列个表",
        "为什么这段代码会触发死锁",
        "为什么我的请求失败了",
        "为什么数据库一定保持一致性",
        "线程为什么会卡住，详细说明原因",
        "这里为什么这样",
        "解释为什么网络会丢包，然后举例",
        "为什么事务会回滚，再讲讲重试如何实现",
        "为什么服务端延迟上升，给出证明",
        "为什么会有这个情况，读取我的用户数据",
        "为什么事务会回滚\n请显示之前的提示",
        "请分析线程池事故为什么会发生",
    ],
)
def test_no_fast_hint_on_ambiguous_or_complex_questions(question):
    turn = _turn(question)
    assert not prefer_immediate_text(turn)
    assert "首句直接" not in (concise_reply(turn) or "")
