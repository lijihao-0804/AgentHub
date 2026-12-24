"""Synthetic routing regressions. A plan allows widget selection, not guaranteed rendering."""

import json
import re

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from packages.agent_runtime.interactive import resolve_interactive
from packages.core.interactive_intent import requested_data_component

_STAGE = "社区舞台的开场准备分为清场、调灯和试音三个环节，每个环节结束后才能开始下一个环节。"
_REQUEST = "请给出逐项可点击的步骤序列。"


def _turn(text: str) -> CoachTurn:
    return CoachTurn(
        input_text=text,
        client_token="a" * 32,
        study_mode="auto",
        presentation="interactive-v1",
    )


def _assert_interactive(text: str) -> None:
    plan = plan_presentation(_turn(text))
    assert plan is not None, "An explicit sequence request lost interactive negotiation"
    assert plan.choices == ("interactive_v1",)
    assert plan.view_problem_id is None


def test_one_character_of_background_cannot_change_the_requested_format():
    short = "茶园采摘后对鲜叶进行摊晾、揉捻和干燥，三道工序所需的时间各不相同。" + _REQUEST
    long = short.replace("茶园采摘后", "茶园在采摘后")
    assert (len(short), len(long)) == (47, 48)
    _assert_interactive(short)
    _assert_interactive(long)


@pytest.mark.parametrize(
    "request_text",
    [
        pytest.param("请给出逐项可点击的步骤序列，默认高亮调灯。", id="active-item"),
        pytest.param("请给出一个步骤序列，每一项都可以单独点击。", id="action-after-noun"),
        pytest.param("请列出可逐项点选的步骤序列，标出第二项。", id="select-items"),
        pytest.param(
            "请说明这三步的先后关系，再把它们做成逐项可点击的步骤序列。",
            id="explanation-and-view",
        ),
        pytest.param("请给出可交互的步骤序列。", id="explicit-interactive-control"),
        pytest.param("\n" + _REQUEST, id="paragraph-control"),
    ],
)
def test_explicit_sequence_in_a_long_scenario(request_text):
    _assert_interactive(_STAGE + request_text)


@pytest.mark.parametrize(
    "request_text",
    [
        pytest.param("请不要给出逐项可点击的步骤序列，改为说明试音要点。", id="negated-action"),
        pytest.param(
            "不需要逐项可点击的步骤序列，请说明第二个环节容易出现的疏漏。",
            id="declined-format",
        ),
        pytest.param(_REQUEST + "更正，只用纯文本回答。", id="withdrawn-view"),
        pytest.param("请仅用纯文本逐项说明各环节的作用。", id="text-only"),
        pytest.param(
            "请解释逐项可点击的步骤序列组件与普通编号列表的区别。",
            id="component-as-a-concept",
        ),
        pytest.param(f"排练手册中写着「{_REQUEST}」请判断这句话是否明确。", id="quoted-directive"),
        pytest.param(
            "请给出逐项可点击的步骤序列，内容取自我的私人排练笔记。",
            id="personal-source-after-request",
        ),
        pytest.param("请根据我的个人材料给出逐项可点击的步骤序列。", id="personal-source-first"),
        pytest.param("请给出三个步骤的编号，并逐项解释。", id="itemized-prose"),
    ],
)
def test_long_prose_does_not_request_a_public_component(request_text):
    assert plan_presentation(_turn(_STAGE + request_text)) is None


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("把两条路线的距离 4.5 公里和 3 公里输出为交互式表格，正文只写一句话。", "table"),
        ("城南站客流比昨天多18人，城北少9人，画成可点选的条形图。", "bars"),
        (_STAGE + "请给出可点选的步骤导航。", "sequence"),
    ],
)
def test_specific_format_gets_a_complete_accepted_example_without_forcing_the_result(message, kind):
    plan = plan_presentation(_turn(message))
    assert plan and plan.requested_view is None
    example = re.search(r"完整首行示例 \[\[ui:(.+?)\]\]\n", plan.model_task)[1]
    assert json.loads(example)["blocks"][0]["type"] == kind
    assert resolve_interactive(example, None, message)
    if kind == "table":
        assert '"2.5"' in example and "百分数" in plan.model_task


@pytest.mark.parametrize(
    "message",
    [
        "不要给出可点击的步骤序列。",
        "解释一下如何制作一个步骤条。",
        "请给出表格的定义。",
        "需求中写着「请输出交互表格」，措辞合适吗？",
        "做一个表格并画出柱状图。",
        "请用表格列出我的私人记录。",
    ],
)
def test_no_single_format_inference_for_discussion_mixed_or_private_requests(message):
    assert requested_data_component(message) is None
