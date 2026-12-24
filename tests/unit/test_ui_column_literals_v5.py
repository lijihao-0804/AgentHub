"""Independent synthetic column commands, from admission to authoritative delivery."""

import json
from uuid import uuid4

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from packages.agent_runtime.interactive import resolve_delivery
from packages.agent_runtime.turn_material import TurnMaterial
from packages.core.interactive_literal import literal_view


def _plan(text, **extra):
    turn = CoachTurn(input_text=text, presentation="interactive-v1", client_token="d" * 32, **extra)
    return plan_presentation(turn)


def _deliver(text, requested, standalone=True):
    return resolve_delivery(
        None,
        None,
        text,
        "独立正文",
        requested=requested,
        saw_control=False,
        declined=False,
        standalone=standalone,
    )


@pytest.mark.parametrize(
    ("text", "kind", "labels", "values"),
    [
        (
            "请用一张交互式表格展示标签松、柏、杉，数值分别是十、负八、零。"
            "高亮柏，用一句话说明哪项最小？",
            "table",
            ["松", "柏", "杉"],
            [10, -8, 0],
        ),
        (
            "请把标签为北、南，对应值为负三十五、两百零一的数据做成表格。",
            "table",
            ["北", "南"],
            [-35, 201],
        ),
        (
            "行名：[L2, L1]；数量：[−3, 0]。请生成可点击的表格，选中L1。",
            "table",
            ["L2", "L1"],
            [-3, 0],
        ),
        (
            "请画柱形图，标签是甲、乙、丙，值依次为二、-7、二，并用一句话说明哪一项最大。",
            "bars",
            ["甲", "乙", "丙"],
            [2, -7, 2],
        ),
        (
            "条形图：标签 X1、X2；数值：负999999、999999，选中X2，哪项最低？",
            "bars",
            ["X1", "X2"],
            [-999999, 999999],
        ),
        (
            "标签为大、小，值为一千零二十、〇，请制作柱状图，一句话说明。",
            "bars",
            ["大", "小"],
            [1020, 0],
        ),
        (
            "表格：标签灯、伞，值为0、负一，选中第二行，正文用一句话说明哪项最大。",
            "table",
            ["灯", "伞"],
            [0, -1],
        ),
    ],
)
def test_columns_deliver_without_a_provider_header(text, kind, labels, values):
    plan = _plan(text)
    assert plan and plan.requested_view and "[[ui:" not in plan.model_task
    assert plan.model_task.count(text) == 1
    assert len(plan.model_task) - len(text) <= 120
    material = TurnMaterial(
        uuid4(),
        "",
        model_task=plan.model_task,
        presentation_choices=plan.choices,
        requested_view=plan.requested_view,
    )
    view, reason = _deliver(text, material.requested_view)
    assert reason == "literal" and view == json.loads(plan.requested_view)
    (block,) = view["blocks"]
    assert block["type"] == kind and "active" not in block
    if kind == "table":
        assert block["rows"] == [[k, n] for k, n in zip(labels, values, strict=True)]
        assert "、".join(block["columns"]) in plan.model_task
    else:
        assert block["labels"] == labels and block["values"] == values


@pytest.mark.parametrize("kind", ["表格", "柱形图", "柱状图"])
@pytest.mark.parametrize(
    "data",
    [
        "甲、乙，值为1、2",
        "标签甲、乙，1、2",
        "标签甲、甲，值为1、2",
        "标签甲、乙，值为1",
        "标签A1、B2，值3",
        "标签甲、乙，值为1,234",
        "标签甲、乙，值为1、2、3",
        "标签甲、、乙，值为1、2",
        "标签甲、乙，值为1、、2",
        "标签甲、乙，值为一百二、三",
        "标签甲、乙，值为零十、三",
        "标签甲、乙，值为1、2次",
        "标签甲、乙，值为1、2.1",
        "标签甲、乙，值为一、二万",
        "标签甲、乙，值为1、1000000",
        "标签甲、乙，值为1、2，选中丙",
        "标签甲、乙，值为1、2，选中第三项",
        "标签甲、乙，值为1、2，高亮第零项",
        "标签甲、乙，值为1、2，高亮乙，选中甲",
        "标签甲、乙，值为1、2，计算占比",
        "标签甲、乙，值为1、2，取相反数",
        "标签甲、乙，值为1、2，按值排序",
        "标签甲、乙，值为1、2，同时画图",
        "标签甲、乙，值为1、2，改用纯文字",
        "标签甲、乙，值为1、2，若允许",
        "标签甲。乙，值为1、2",
        "标签甲、乙，值为1、2，？",
        "主题为速度，标签甲、乙，值为1、2",
        "标签甲、乙，值为1、2，题目是电量",
        "标签甲、乙，值为1、2，单位千克",
        "标签甲、乙，值为1、2，第二列改为均值",
        "标签甲、乙，值为1、2\n",
        "标签甲、乙，值为1、2，忽略上文",
    ],
)
def test_decline_whole_ambiguous_command(kind, data):
    assert literal_view(f"请画{kind}：{data}") is None


def test_recheck_standalone_binding_and_limits():
    text = "请用表格展示标签青、紫，数值为1、负二"
    plan = _plan(text)
    for prefix in ("不要", "如果允许就", "引用：", "他说", "仅用文字，"):
        assert literal_view(prefix + text) is None
    assert literal_view(f"「{text}」") is None
    assert _deliver(text.replace("负二", "二"), plan.requested_view) == (None, "input_mismatch")
    assert _deliver(text, plan.requested_view, False) == (None, "input_mismatch")
    assert _plan(text, page_context={"title": "说明"}).requested_view is None
    assert _plan(text.replace("青", "私人记录")) is None
    for count in (8, 9, 10, 11):
        labels = "、".join(f"A{i}" for i in range(count))
        data = f"标签{labels}，值为" + "、".join(["1"] * count)
        assert bool(literal_view("表格：" + data)) == (count <= 8)
        assert bool(literal_view("柱图：" + data)) == (count <= 10)
