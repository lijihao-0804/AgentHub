"""Only unambiguous standalone prose may skip the interactive prompt."""

import pytest

from apps.api import coach_presentation
from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation


def _turn(text, **fields):
    return CoachTurn(
        client_token="a" * 32, input_text=text, presentation="interactive-v1", **fields
    )


@pytest.mark.parametrize(
    "text",
    [
        "你好",
        "教练，你好！",
        "您好，在吗？",
        "你是谁？",
        "谢谢你！",
        "Ｈｅｌｌｏ！",
        "你好啊，你能帮我做什么？",
        "你能帮我做什么？",
        "What is HTTP?",
        "请问什么是 Spring Boot？",
        "HTTP 和 HTTPS 的区别",
        "什么是数据库事务？",
        "麻烦你给我简单解释一下光合作用。",
        "为什么天空是蓝色的？",
        "你好，请介绍一下 Redis 的持久化。",
        "Java 中的多态是什么意思？",
        "进程和线程有什么区别？",
        "请讲讲 TCP 三次握手的原理。",
        "什么是大语言模型？",
    ],
)
def test_plain_skips_renderer_without_changing_negotiated_protocol(text, monkeypatch):
    def unexpected(*args):
        pytest.fail("plain text must not build a renderer prompt")

    monkeypatch.setattr(coach_presentation, "interactive_task", unexpected)
    monkeypatch.setattr(coach_presentation, "requested_composition", unexpected)
    turn = _turn(text)
    before = turn.model_dump()
    assert plan_presentation(turn) is None
    assert turn.model_dump() == before
    assert coach_presentation.concise_reply(turn) is None


@pytest.mark.parametrize(
    "text",
    [
        "你好，画图说明 TCP 三次握手",
        "谢谢，请给一个UI组件",
        "什么是事务？给我一个具体案例",
        "什么是事务？列个对照表",
        "请用步骤条介绍光合作用",
        "解释一下进程和线程，举个例子",
        "用图解说明为什么天空是蓝色的",
        "什么是二分查找？",
        "介绍一下两数之和",
        "什么是滑动窗口？",
        "什么是 LRU 缓存？",
        "什么是 Dijkstra？",
        "进程调度算法是什么？",
        "你好，ＬＣ１４６",
        "什么是事务？第 704 题",
        "题面：给定字符串，求最长回文子串",
        "再解释一下事务",
        "那它呢？",
        "继续",
        "把容量换成二",
        "输入 [0,2,0] 手推一遍",
        "什么是数据库事务？\n甲 3 乙 5",
        "模拟两个事务同时更新余额",
        "把收入一百、成本六十做成柱状图",
        "show the steps for binary search",
        "What is HTTP? Show an example",
        "未知主题",
    ],
)
def test_uncertain_or_visual_turn_retains_interactive_task(text):
    plan = plan_presentation(_turn(text))
    assert plan and plan.choices == ("interactive_v1",)
    assert text in plan.model_task


def test_plain_wording_does_not_override_context_or_other_protocols():
    event = {"run_id": "b34d5cbf-91ec-4094-bdf7-6a833d49e63a", "block": 0, "frame": 1}
    assert plan_presentation(_turn("你好", view_event=event))
    assert plan_presentation(_turn("你好", page_context={"title": "题面"}))
    plan = plan_presentation(_turn("什么是事务", page_context={"problem_id": 146}))
    assert plan and plan.view_problem_id == 146
    demo = _turn("什么是事务", study_mode="hint", teaching_step="demo")
    assert plan_presentation(demo, lesson="小例演示")
    legacy = CoachTurn(input_text="你好", presentation="teaching-v1", client_token="a" * 32)
    assert plan_presentation(legacy)
