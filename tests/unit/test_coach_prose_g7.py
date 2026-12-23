"""Synthetic prompt-routing regressions. No model, network or persisted conversation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import lesson_task
from apps.api.coach_presentation import (
    concise_reply,
    plan_presentation,
    prefer_balanced_text,
    prefer_immediate_text,
    requires_deep_answer,
)


def _turn(text, **fields):
    return CoachTurn(
        input_text=text, client_token="a" * 32, **{"presentation": "interactive-v1", **fields}
    )


@pytest.mark.parametrize(
    "text",
    [
        "谈谈线程池的工作流程和拒绝策略。",
        "面试时怎样说明一个系统的可靠性？",
        "RPC 和 REST 怎么选？请结合一个例子说明取舍。",
        "接口幂等怎么做？",
        "什么是背压？",
        "讲讲分布式事务的实现思路，给个例子。",
        "面试题：如何评估一个服务的可用性？",
        "Explain the tradeoffs of asynchronous replication.",
    ],
)
def test_renderer_advertisement_is_not_a_request_for_a_widget(text):
    payload = _turn(text)
    assert plan_presentation(payload) is None
    task = concise_reply(payload)
    assert task.count(text) == 1
    assert "适用边界" in task and "限长优先" not in task
    assert "[[ui:" not in task and "show_animation" not in task
    assert len(task) - len(text) < 220
    # Choosing prose must not become an instruction to disable thinking.
    assert not prefer_immediate_text(payload)
    assert not prefer_balanced_text(payload)


def test_expansion_and_length_are_independent_from_rendering():
    detailed = _turn("请详细分析并发控制的成本和收益。")
    assert plan_presentation(detailed) is None
    assert requires_deep_answer(detailed)
    assert "从条件推到结果" in concise_reply(detailed)
    assert "限长优先" not in concise_reply(detailed)
    brief = _turn("简述线程池的工作流程。")
    assert plan_presentation(brief) is None
    assert "限长优先" in concise_reply(brief)


@pytest.mark.parametrize(
    "text",
    [
        "面试时怎样说明一个系统的可靠性？请用步骤条展示。",
        "讲讲分布式事务的实现思路，配一张时序图。",
        "接口幂等怎么做？请演示。",
        "谈谈线程池的工作流程，用表格对比。",
        "谈谈线程池的工作流程，用动\u200b画说明。",
        "Explain RPC. Draw a chart.",
        "面试中怎么解释第146题？",
        "面试时怎么解释两数之和？",
        "面试时怎么讲二分查找？输入 [1,3,5]，目标 3。",
        "继续讲刚才项目中网关的取舍。",
        "面试官接着追问我的项目，怎么回答？",
    ],
)
def test_visuals_examples_and_history_keep_their_renderer(text):
    plan = plan_presentation(_turn(text))
    assert plan is not None and plan.choices == ("interactive_v1",)
    assert "[[ui:" in plan.model_task


def test_material_and_followup_never_leak_across_calls():
    text = "谈谈线程池的工作流程和拒绝策略。"
    page = _turn(text, page_context={"problem_id": 146, "public_notes": "private-sentinel"})
    selected = _turn(text, view_event={"run_id": str(uuid4()), "block": 0, "frame": 0})
    for payload in (page, selected):
        plan = plan_presentation(payload)
        assert plan is not None and "private-sentinel" not in plan.model_task
        assert not prefer_immediate_text(payload) and not prefer_balanced_text(payload)
    assert plan_presentation(_turn(text)) is None
    assert "private-sentinel" not in concise_reply(_turn(text))


def test_lesson_and_code_paths_keep_stop_and_evidence_boundaries():
    demo = _turn("谈谈线程池的工作流程。", study_mode="hint", teaching_step="demo")
    plan = plan_presentation(demo, lesson=lesson_task(demo))
    assert "待预测" in plan.model_task
    source = "private_sentinel = 1"
    code = _turn(
        "接口幂等怎么做？", study_mode="code", presentation="code-v1", practice_snapshot=source
    )
    review = plan_presentation(code)
    assert "静态走查、未运行" in review.model_task and source not in review.model_task
    assert not prefer_immediate_text(code) and not prefer_balanced_text(code)


def test_legacy_negotiation_remains_separate():
    legacy = _turn("谈谈线程池的工作流程。", presentation="teaching-v1")
    assert plan_presentation(legacy) is not None
    assert plan_presentation(CoachTurn(input_text=legacy.input_text, client_token="a" * 32)) is None


@pytest.mark.parametrize(
    "text",
    [
        "你好呀，你能帮我准备面试吗？",
        "嗨，想请你帮我准备一下技术面试",
        "您好！请问你可以陪我练习面试吗？",
        "你好，可以帮我复习吗？",
        "教练你好，我想准备校招面试。",
        "你好呀，你能帮我准备 Java 后端面试吗？",
        "Hi, can you help me prepare for an interview?",
        "你好呀，可以帮我吗？",
        "你好，能陪我聊聊吗？",
        "你能帮我做些什么？",
    ],
)
def test_opening_is_just_the_original_turn_without_a_length_instruction(text):
    payload = _turn(text)
    assert plan_presentation(payload) is None
    assert concise_reply(payload) is None


@pytest.mark.parametrize(
    "text",
    [
        "请介绍一下背压的概念",
        "服务降级是什么意思？",
        "聊聊消息积压",
        "怎么理解内聚和耦合？",
        "“最终一致性”是什么？",
        "你好呀，什么叫读放大？",
    ],
)
def test_open_vocabulary_concepts_keep_explanation_without_widget_schema(text):
    payload = _turn(text)
    assert plan_presentation(payload) is None
    task = concise_reply(payload)
    assert text in task and "适用边界" in task and "[[ui:" not in task


@pytest.mark.parametrize(
    "text",
    [
        "你好呀，你能帮我准备面试吗？请展示一个动画。",
        "你好，可以帮我复习第146题吗？",
        "你好，继续上次的面试。",
        "你好，讲讲刚才那一步。",
        "请解释一下",
        "解释它的含义",
        "讲讲原来的例子",
        "请解释什么是最长回文子串",
        "什么是最长回文子串？",
        "聊聊两数之和。",
        "你好，按原来的例子再演示一次。",
    ],
)
def test_salutation_and_definition_prefixes_do_not_cancel_context(text):
    assert plan_presentation(_turn(text)) is not None


@pytest.mark.asyncio
async def test_actual_coach_task_and_binding_across_greeting_visual_and_concept(monkeypatch):
    from apps.api.routes import coach

    thread_id, conversation_id = uuid4(), uuid4()
    access = SimpleNamespace(context=object(), subject_id=uuid4(), agent_id=uuid4())
    bindings = SimpleNamespace(require=AsyncMock(return_value=thread_id))
    reserve = AsyncMock()
    submit = AsyncMock()
    monkeypatch.setattr(coach, "get_db_session_factory", lambda request: object())
    monkeypatch.setattr(coach, "CoachBindings", lambda factory: bindings)
    monkeypatch.setattr(coach, "reserve_request", reserve)
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    greeting = "你好呀，你能帮我准备面试吗？"
    for text, visual in [
        (greeting, False),
        ("你好呀，你能帮我准备面试吗？再演示一下第146题。", True),
        ("接着播放刚才的动画。", True),
        ("服务降级是什么意思？", False),
    ]:
        payload = _turn(text).model_copy(update={"client_token": uuid4().hex})
        await coach.stream_turn(conversation_id, payload, object(), access)
        sent = submit.await_args.kwargs
        assert sent["thread_id"] == thread_id
        assert sent["input_text"] == text and sent["client_token"] == payload.client_token
        assert bindings.require.await_args.kwargs["conversation_id"] == conversation_id
        assert reserve.await_args.kwargs["client_token"] == payload.client_token
        assert sent["redact_interactive"] is not visual
        task = sent["model_task"]
        if visual:
            assert sent["presentation_choices"] == ("interactive_v1",)
            assert "[[ui:" in task
        else:
            assert not sent["presentation_choices"] and not sent["suggest_topic"]
            assert sent["view_problem_id"] is None and sent["requested_view"] is None
            assert "[[ui:" not in task and "show_animation" not in task
            assert task.count(text) == 1
            if text == greeting:
                assert task == text + "\n本轮仅用正文作答，不输出任何组件或控制标记。"
