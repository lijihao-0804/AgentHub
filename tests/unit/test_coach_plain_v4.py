"""Only unambiguous standalone prose may skip the interactive prompt."""

import pytest

from apps.api import coach_presentation
from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation, prefer_immediate_text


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
        "解释一下进程和线程，举个例子",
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
    prompt = coach_presentation.concise_reply(turn)
    if text in {
        "你好",
        "教练，你好！",
        "您好，在吗？",
        "你是谁？",
        "谢谢你！",
        "Ｈｅｌｌｏ！",
        "你好啊，你能帮我做什么？",
        "你能帮我做什么？",
    }:
        assert prompt is None
    else:
        assert prompt and text in prompt and "核实附带断言" in prompt
        assert "必要条件" not in prompt and "适用条件" not in prompt
        assert "interactive-v1" not in prompt and len(prompt) < len(text) + 200


@pytest.mark.parametrize(
    "text",
    [
        "你好，画图说明 TCP 三次握手",
        "谢谢，请给一个UI组件",
        "什么是事务？给我一个具体案例",
        "什么是事务？列个对照表",
        "请用步骤条介绍光合作用",
        "解释一下进程和线程，举个例子，用图解演示",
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


@pytest.mark.parametrize(
    "text",
    [
        "你好！",
        "谢谢你",
        "你是谁？",
        "请用一句话介绍一下你自己。",
        "请用一句话解释为何线程池需要有界队列。",
        "用两句话说明为什么 LRU 里读取一个已存在的键也要更新顺序。不要图。",
        "简述数据库事务。",
        "请简要说明 TCP 三次握手的作用。",
        "什么是光合作用？",
        "What is HTTP?",
        "进程和线程有什么区别？",
        "请简单解释一下 LRU 缓存。",
        "只用文字解释一下 LRU，不要动画。",
        "用一句话概括ＬＲＵ的核心思想。",
        "什么是 LRU 缓存？请简短回答。",
        "不要图解，只用文字说明 LRU 的淘汰规则。",
        "LRU Cache 是什么意思？",
        "只用一句话回答：LRU 淘汰谁？",
        "What is an LRU cache?",
        "请用一句话解释什么是事务。",
    ],
)
@pytest.mark.parametrize("presentation", [None, "interactive-v1", "teaching-v1"])
def test_immediate_is_independent_of_advertised_capability(text, presentation):
    fields = {"presentation": presentation} if presentation else {}
    turn = CoachTurn(input_text=text, client_token="a" * 32, **fields)
    before = turn.model_dump()
    assert prefer_immediate_text(turn) is True
    assert turn.model_dump() == before


@pytest.mark.parametrize(
    "text",
    [
        "你好，请用动画解释 LRU",
        "画图说明数据库事务",
        "什么是 LRU？再做个表格",
        "第146题，只要短答",
        "简述 LRU 的实现代码",
        "请用一句话证明 LRU 的正确性",
        "简述 LRU 的时间复杂度",
        "只用文字手推 LRU，容量二，先读甲再读乙",
        "请详细解释事务隔离",
        "什么是事务？请举反例",
        "请用一句话计算 17 * 23",
        "短答，为什么服务突然变慢了？",
        "用两句话解释为什么数据库突然超时",
        "用一句话说明为什么线程池一定保证执行顺序",
        "帮我排查数据库死锁",
        "请写一份学习计划",
        "用一句话回答，这一定正确吗？",
        "解释一下它",
        "继续",
        "自己",
        "LRU",
        "一句话回答：LRU",
        "LRU 淘汰谁？容量为 3，输入 A B C D",
        "简述未知主题",
        "你好\n请简述数据库",
        "你\u200b好",
        "请介绍一下事务的优缺点",
    ],
)
def test_thinking_retained_for_tasks_and_uncertainty(text):
    assert prefer_immediate_text(_turn(text)) is False


def test_immediate_requires_standalone_auto_turn():
    event = {"run_id": "b34d5cbf-91ec-4094-bdf7-6a833d49e63a", "block": 0, "frame": 1}
    assert not prefer_immediate_text(_turn("你好", view_event=event))
    assert not prefer_immediate_text(_turn("你好", page_context={"title": "标题"}))
    assert not prefer_immediate_text(_turn("你好", study_mode="hint", teaching_step="demo"))
    turn = CoachTurn(input_text="你好", client_token="a" * 32)
    for mode in ("review", "hint", "code"):
        assert not prefer_immediate_text(turn.model_copy(update={"study_mode": mode}))
    # Isolate every guard even for combinations disallowed on the wire.
    for field in ("practice_snapshot", "teaching_step", "learning_context"):
        assert not prefer_immediate_text(turn.model_copy(update={field: object()}))
