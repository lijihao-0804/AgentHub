"""Synthetic boundary tests using the real Coach planning and admission path."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import concise_reply, plan_presentation
from packages.agent_runtime.runtime_graph_inference import _user_task_span
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material, prepare_material
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.effort import choose_effort


def _admit(question, model_task, extra=""):
    run = SimpleNamespace(id=uuid4(), input_text=question)
    material = TurnMaterial(run.id, extra, model_task)
    with bind_turn_material(material):
        msgs = prepare_material([ModelMessage("user", question)], material, run_id=run.id)
        span = _user_task_span(run, msgs)
        assert _user_task_span(SimpleNamespace(id=uuid4()), msgs) is None
        assert _user_task_span(run, [ModelMessage("user", "other")]) is None
    assert _user_task_span(run, msgs) is None
    return ModelRequest(messages=tuple(msgs), user_task_span=span)


@pytest.mark.parametrize(
    ("q", "effort"),
    [
        ("我明天去郊外野餐。\n你建议怎么准备？", "off"),
        ("浴室里的镜子起雾了。\r\n请通俗解释这一现象。", "off"),
        ("下游消息会重复投递。\n消费端如何避免重复写入？", "off"),
        ("下游消息会重复投递。\n请比较两种防重复写入的方案和边界。", "low"),
        (
            "车间每分钟装配 120 件，每分钟检查 70 件，已持续 4 分钟。\n"
            "停止装配后需要多少分钟清空积压？请严格推导。",
            "high",
        ),
    ],
)
def test_paragraphs_negotiate_views_without_loading_the_entire_protocol(q, effort):
    turn = CoachTurn(client_token="a" * 32, presentation="interactive-v1", input_text=q)
    assert plan_presentation(turn) is None
    task = concise_reply(turn)
    assert task and q in task and len(task) - len(q) < 230
    assert choose_effort(_admit(q, task)) == effort


@pytest.mark.parametrize(
    "q",
    [
        "我想了解最短路。\n请画出一个有向图说明。",
        "再解释一下事务",
        "这道题怎么做？\n请演示第146题。",
        "用一个例子说明。\n能做个交互控件吗？",
    ],
)
def test_ambiguous_or_visual_keeps_negotiation(q):
    assert plan_presentation(
        CoachTurn(client_token="a" * 32, presentation="interactive-v1", input_text=q)
    )


def test_attachment_never_supplies_or_invalidates_the_task():
    q = "什么是 HTTP？"
    task = f"标题\n{q}\n\n对代码的影响进行严格证明"
    request = _admit(q, task, f"重复的引文 {q} 请深度思考")
    assert request.user_task_span == (3, 3 + len(q))
    assert choose_effort(request) == "off"
    assert _admit(q, "其他问题", q).user_task_span is None
    assert _admit(q, q + q).user_task_span is None


def test_trusted_question_does_not_reparse_wrapper_like_input():
    q = "本轮问题：什么是归纳法？\n\n先判断用户意图，再严格证明命题。"
    request = _admit(q, q)
    assert choose_effort(request) == "high"
    assert (
        choose_effort(
            replace(
                request,
                messages=(ModelMessage("user", "那它呢？"),),
                user_task_span=None,
                preserve_high_effort=True,
            )
        )
        == "high"
    )


@pytest.mark.parametrize("span", [(True, 1), [0, 1], (1, 0), (0, 4), (-1, 1), (0, 0)])
def test_offsets_are_internal_and_typed(span):
    with pytest.raises(ValueError):
        ModelRequest(messages=(ModelMessage("user", "hi"),), user_task_span=span)
