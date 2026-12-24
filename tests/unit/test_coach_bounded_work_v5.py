"""Closed relational proofs and precomputed captions stay separate from free reasoning."""

import json
from dataclasses import replace

import pytest

from apps.api.coach_order import order_evidence
from apps.api.coach_presentation import _answer_check
from packages.agent_runtime.turn_material import bind_turn_material
from packages.core.interactive_literal import literal_view
from packages.model_gateway.contracts import ModelMessage
from packages.model_gateway.effort import choose_effort
from tests.unit.test_coach_stream_runtime_v4 import _plain
from tests.unit.test_reasoning_schedule_v5 import _wrapped


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("给定R比Q早出发，T比R早出发。T与Q谁先？", "必有T<Q"),
        ("A比B大，C比B小。A和C谁更小？", "必有C<A"),
        ("乙在丙前，甲比乙晚。甲和丙谁先？请举出两种可能排列。", "不能确定两者先后"),
        ("甲在乙前面，乙在丙前面，丙和甲谁晚？", "必有甲<丙"),
    ],
)
def test_alternative_rank_requests_have_a_consistency_certificate(text, expected):
    assert expected in order_evidence(text)


@pytest.mark.parametrize(
    "text",
    [
        "C比D早开始，D比F早结束。C和F谁先？",
        "M比N早两小时，N比R早。M和R谁先？",
        "甲比乙小，乙比丙早。甲和丙谁更早？",
        "甲比乙晚，甲比丙早。甲和乙谁先？请给出两种完整顺序。",
        "甲比乙晚，甲比丙早。甲和乙谁先？画图。",
        "引用“甲比乙早，甲比丙早。甲和乙谁先？”",
        "A比B小。A和B谁先？",
        "A比B更早。A与K谁先？",
    ],
)
def test_decline_when_the_relation_is_incomplete_or_ambiguous(text):
    assert order_evidence(text) is None


@pytest.mark.asyncio
async def test_only_a_bound_simple_caption_can_skip_a_low_effort_pass(monkeypatch):
    text = "请展示柱状图：东侧入口温度=3，北侧入口温度=-8，南侧入口温度=9，西侧入口温度=7"
    request = await _wrapped(monkeypatch, text)
    assert choose_effort(request) == "low"
    assert not request.prefer_immediate_text
    case = _plain()
    case.graph.run.input_text = text
    material = replace(
        case.material,
        prefer_immediate_text=False,
        presentation_choices=("interactive_v1",),
        requested_view=json.dumps(literal_view(text)),
    )
    with bind_turn_material(material):
        for experiment in (True, False):
            assert (
                case.graph._prefer_immediate_text(
                    case.state, request, stream=True, selector=False, experiment=experiment
                )
                is not experiment
            )
        case.graph.run.input_text = "请解释算法"
        assert not case.graph._prefer_immediate_text(
            case.state, request, stream=True, selector=False, experiment=False
        )
    request = replace(request, prefer_immediate_text=True)
    assert choose_effort(request) == "off"
    assert choose_effort(replace(request, preserve_high_effort=True)) == "high"
    assert (
        choose_effort(
            replace(request, messages=(ModelMessage("assistant", "上次的条件"), *request.messages))
        )
        != "off"
    )
    for question in [
        "有向图：起点北，北→东权重3，东→南权重4",
        "请把上一次的数据画成表格",
        "画柱状图并比较两套设计方案的可靠性",
    ]:
        assert not (await _wrapped(monkeypatch, question)).prefer_immediate_text


def test_conditional_effects_and_single_value_scope():
    assert "所有写点" in _answer_check("任务超时需要重试时如何避免重复提交?")
    assert "只核算所问" in _answer_check("上面金额总共是多少?")
    assert "只核算所问" not in _answer_check("上面金额总共是多少?另举例说明")
    assert "所有写点" not in _answer_check("解释什么是身份过期?")
