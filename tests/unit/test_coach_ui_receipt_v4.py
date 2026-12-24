"""Negotiated, one-request delivery exposes only an outcome code in metadata."""

from dataclasses import replace

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from packages.agent_runtime.interactive import resolve_interactive
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata

ASK = "请用交互式表格比较两种公开方案的成本。"
TABLE = "| 方案 | 单价 |\n| :--- | ---: |\n| 甲 | 01.00 |\n| 乙 | -0 |"


def _plan(question):
    return plan_presentation(
        CoachTurn(input_text=question, client_token="f" * 32, presentation="interactive-v1")
    )


@pytest.mark.parametrize(
    ("question", "pid"),
    [
        ("从第20题切换到移动零，演示一下", 283),
        ("不要用表格，请画柱状图展示东区7、西区9", None),
        ("不需要条形图，给出交互式表格展示两地的产量", None),
    ],
)
def test_destination_and_local_veto(question, pid):
    plan = _plan(question)
    assert plan and plan.view_problem_id == pid


@pytest.mark.parametrize(
    "question",
    [
        "不要图，只用文字。给我画柱状图。",
        "请用表格列出我最近一周的错题和提交时间",
        "请给我一张表格。不要用表格。",
    ],
)
def test_veto(question):
    assert _plan(question) is None


def test_non_exercise_ids_and_excluded_formats():
    assert _plan("请用表格展示商品 #12、#14 的库存数。").view_problem_id is None
    assert _plan("请用表格和动画展示两题 #12、#14。") is None
    raw = '{"v":1,"blocks":[{"type":"bars","title":"年报","labels":["甲","乙"],"values":[9,2]}]}'
    assert resolve_interactive(raw, None, "不要柱状图，请给出表格。") is None
    assert resolve_interactive(raw, None, "不要表格，请给出柱状图。")
    assert not _safe_step_metadata({"ui_delivery": "this must not be logged"})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "stream"])
@pytest.mark.parametrize(
    ("question", "prefix", "expected"),
    [
        (ASK, "", "visible_table"),
        (ASK, "[[ui:none]]\n", "declined"),
        (ASK, '[[ui:{"v":9,"blocks":[]}]]\n', "schema_rejected"),
        (ASK, "[[ui:bad]]\n", "control_rejected"),
        (
            "请画柱状图：林6，海8",
            '[[ui:{"v":1,"blocks":[{"type":"bars","title":"例子","labels":["林","海"],"values":[8,6]}]}]]\n',
            "literal",
        ),
    ],
)
async def test_single_step_delivery(mode, question, prefix, expected):
    plan = _plan(question)
    body = TABLE if question == ASK else "两地相差二。"
    t = _case(mode, prefix + body, finish_reason="stop")
    t.graph.run.input_text = question
    material = replace(
        t.material,
        model_task=plan.model_task,
        presentation_choices=plan.choices,
        requested_view=plan.requested_view,
    )
    with bind_turn_material(material):
        result = await t.graph.model(t.state)
    assert len(t.requests) == 1 and result["final_output"] == body
    if mode == "stream":
        assert "".join(_deltas(t.graph)) == body
    meta = _metadata(t.graph)
    assert meta["ui_delivery"] == expected
    assert all(value not in repr(meta) for value in (question, "01.00", "[[ui:"))
    view = t.graph.service._append_step.await_args.kwargs.get("coach_view")
    if expected == "literal":
        assert view["blocks"][0]["values"] == [6, 8]
    elif expected == "visible_table":
        assert view["blocks"][0]["rows"] == [["甲", "01.00"], ["乙", "-0"]]
    else:
        assert view is None
