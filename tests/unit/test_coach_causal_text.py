"""Standalone causal explanations should not incur widget generation."""

import pytest

from apps.api.coach_presentation import (
    concise_reply,
    plan_presentation,
    prefer_balanced_text,
    prefer_immediate_text,
    requires_deep_answer,
)
from tests.unit.test_coach_plain_v4 import _turn


@pytest.mark.parametrize(
    "question",
    [
        "为什么把线程池的任务队列加大后，用户等到结果的时间反而可能更长？",
        "为什么连接池太大了反而拖累数据库？",
        "服务端为何要限制请求并发量？",
        "为什么 HTTP/2 要多路复用？",
        "数据库为什么需要视图？",
        "某段内存已经不用了，为什么它还被进程持有？",
        "访问网页时，为什么预留高度，就能避免内容突然移位？",
        "为什么网页加载图片时会重新排版？",
        "并发数增多为什么有时处理反而变慢？",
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
        "为什么线程池会饥饿，请用时间轴说明？",
        "为什么缓存会雪崩，分别讨论三种场景？",
        "为什么 TCP 需要三次握手，用时序图演示",
        "请用表格展示客户端为什么会重试",
        "为什么 HTTP/7 才支持这项功能？",
        "请演示为什么数据库需要视图",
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
        "数据库为什么突然访问不了，怎么预防故障",
        "缓存为什么会失效，不用解释，给个演示",
        "网络为何拥堵，如何预防，给出设计",
    ],
)
def test_no_fast_hint_on_ambiguous_or_complex_questions(question):
    turn = _turn(question)
    assert not prefer_immediate_text(turn)
    assert "首句直接" not in (concise_reply(turn) or "")


@pytest.mark.parametrize(
    "form", ["用时间轴说明", "画一张图", "做一个表", "用步骤条表示", "演示给我看"]
)
def test_render_request_wins_even_in_a_causal_question(form):
    turn = _turn("为什么请求会堆积，请" + form)
    assert not prefer_immediate_text(turn)
    assert plan_presentation(turn) is not None


def test_complex_prose_is_independent_of_low_latency_preference():
    turn = _turn("为什么缓存会雪崩，分别讨论三种场景？")
    assert not prefer_immediate_text(turn)
    assert not prefer_balanced_text(turn)
    assert requires_deep_answer(turn)
    assert plan_presentation(turn) is None
    task = concise_reply(turn)
    assert task and task.count(turn.input_text) == 1
    assert "按要求展开各问" in task and "从条件推到结果" in task
    assert "限长优先" not in task and "首句回应原因" not in task and "[[ui:" not in task
