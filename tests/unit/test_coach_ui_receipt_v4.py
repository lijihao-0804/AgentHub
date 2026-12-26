"""Negotiated, one-request delivery exposes only an outcome code in metadata."""

from dataclasses import replace

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from packages.agent_runtime.interactive import resolve_interactive
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.agent_runtime.turn_material import bind_turn_material
from packages.observability.runs import safe_step_metadata
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata
from tests.unit.test_coach_presentation_read import site, store

__all__ = ["site", "store"]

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
    for raw in (None, True, ["delivered"], {"status": "invalid"}, "hidden-marker"):
        assert not _safe_step_metadata({"ui_status_v1": raw})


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "prefix", "expected"),
    [
        ("只用文字解释，不要图。", "[[ui:none]]\n", "not_requested"),
        (ASK, "", "planned_missing"),
        (ASK, "[[ui:none]]\n", "planned_missing"),
        (ASK, "[[ui:HiddenTag]]\n", "invalid"),
        (ASK, '[[ui:{"v":1,"blocks":[]}]]\n', "invalid"),
        ("请画柱状图：林6，海8", "", "delivered"),
        ("请用折线图展示三期数据。", "", "unsupported"),
        ("请播放第9999题的原题动画。", "[[ui:none]]\n", "unsupported"),
        ("请演示第9999题，逐帧交换两个元素。", "", "planned_missing"),
        ("请用表格比较「饼图」和「折线图」。", "", "planned_missing"),
    ],
)
async def test_public_status_from_saved_model_step(site, monkeypatch, question, prefix, expected):
    plan = _plan(question)
    case = _case("stream", prefix + "answer", finish_reason="stop")
    case.graph.run.input_text = question
    material = replace(
        case.material,
        presentation_choices=plan.choices if plan else (),
        view_problem_id=plan.view_problem_id if plan else None,
        requested_view=plan.requested_view if plan else None,
        redact_interactive=plan is None,
    )
    with bind_turn_material(material):
        result = await case.graph.model(case.state)
    assert len(case.requests) == 1
    assert result["final_output"] == "".join(_deltas(case.graph)) == "answer"
    metadata = _metadata(case.graph)
    assert metadata["ui_status_v1"] == expected
    assert "ui_status_v1" not in safe_step_metadata(metadata)
    view = case.graph.service._append_step.await_args.kwargs.get("coach_view")
    site.step(1, safe_metadata=metadata, coach_view=view)

    def unexpected(*args, **kwargs):
        pytest.fail("GET must not rerun the current generation policy")

    monkeypatch.setattr("packages.agent_runtime.interactive.unsupported_view_requested", unexpected)
    response = await site.client.get(site.path)
    assert response.status_code == 200 and response.json()["final_output"] == "answer"
    assert response.json()["presentation_status"] == expected
    assert ("interactive_view" in response.json()) == (expected == "delivered")
    for marker in (question, "[[ui:", "ui_delivery", "ui_status_v1", "HiddenTag"):
        assert marker not in response.text and marker not in repr(case.graph._emit.await_args_list)
    assert (await site.client.get(site.path)).json() == response.json()
    assert "presentation_status" not in (await site.client.post(site.path + "/cancel")).json()
