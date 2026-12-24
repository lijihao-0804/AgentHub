"""Synthetic turns at the Coach prompt, private header and delivery boundaries."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.api import coach_interactive
from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from apps.api.routes import coach
from packages.agent_runtime.interactive import resolve_delivery
from packages.agent_runtime.presentation import CoachOutputParser
from packages.core.interactive_literal import literal_view


def _turn(text, **fields):
    return CoachTurn(
        input_text=text, client_token="a" * 32, presentation="interactive-v1", **fields
    )


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("请画柱状图：左=0，右=−6", "负号和零"),
        ("步骤条：拟定、交接、复核，高亮交接", "第2项是指定焦点"),
        ("有向图：起点西，西→南权重3，南→东权重4", "边权与路径总长"),
    ],
)
def test_literal_binds_original_data_without_building_a_menu(text, rule, monkeypatch):
    monkeypatch.setattr(coach_interactive, "rendering_task", Mock(side_effect=AssertionError))
    plan = plan_presentation(_turn(text))
    assert plan and plan.choices == ("interactive_v1",)
    assert json.loads(plan.requested_view) == literal_view(text)
    assert plan.model_task.count(text) == 1 and rule in plan.model_task
    assert "[[ui:" not in plan.model_task and len(plan.model_task) - len(text) <= 120
    assert "不声称已显示或执行" in plan.model_task


def test_focus_is_not_a_progress_record_for_either_prebound_layout():
    for text in (
        "步骤条：准备、比较、记录，高亮记录",
        "先展示第1题原题动画，再用步骤条展示观察：准备、比较、记录。高亮记录。",
    ):
        plan = plan_presentation(_turn(text))
        sequence = json.loads(plan.requested_view)["blocks"][-1]
        assert sequence["active"] == 2
        assert "第3项是指定焦点" in plan.model_task and "不能据此推断完成" in plan.model_task
        assert "[[ui:" not in plan.model_task


@pytest.mark.parametrize(
    "text",
    [
        "请用交互式表格展示色号和数量，青色9件，红色7件。",
        "请用步骤条展示出发和到站，突出后者",
        "用表格和柱状图展示青色9件、红色7件",
    ],
)
def test_negotiated_task_requires_both_parts_and_keeps_a_parseable_example(text):
    plan = plan_presentation(_turn(text))
    assert plan and plan.requested_view is None
    task = plan.model_task
    assert task.count(text) == 1 and task.count("[[ui:none]]") == 1
    assert "换行" in task and "第二行起必写独立正文" in task
    assert "实际列名" in task and "不代表已完成" in task
    (header,) = re.findall(r"完整首行示例 (\[\[ui:.+\]\])\n", task)
    parser = CoachOutputParser(plan.choices)
    assert parser.feed(header) + parser.finish() == ""
    # Feed a real newline at its own chunk boundary. The example must still
    # resolve under the same schema, with only the body in the visible stream.
    parser = CoachOutputParser(plan.choices)
    body = "独立正文"
    assert parser.feed(header) + parser.feed("\n") + parser.feed(body) + parser.finish() == body
    view, reason = resolve_delivery(
        parser.choice,
        None,
        text,
        body,
        requested=None,
        saw_control=parser.saw_control,
        declined=False,
        standalone=True,
    )
    assert reason == "accepted" and view == json.loads(header[5:-2])


@pytest.mark.parametrize(
    "text",
    ["什么是步骤条？", "交互式表格是什么意思？", "柱状图和条形图有何区别？"],
)
def test_only_the_standalone_format_question_skips_negotiation(text):
    assert plan_presentation(_turn(text)) is None
    assert plan_presentation(_turn(text + "请画柱状图展示南2、北3。"))
    assert plan_presentation(_turn(text, page_context={"title": "分组统计"}))


def test_literal_fast_path_does_not_bypass_veto_or_context():
    for text in ("请画柱状图：个人成绩=3、乙=1", "请画柱状图：无图=3、乙=1"):
        assert literal_view(text)
        assert plan_presentation(_turn(text)) is None
    text = "步骤条：甲、乙、丙，高亮乙"
    for context in (
        {"page_context": {"title": "分组统计"}},
        {"view_event": {"run_id": str(uuid4()), "block": 0, "frame": 0}},
    ):
        plan = plan_presentation(_turn(text, **context))
        assert plan and plan.requested_view is None


@pytest.mark.asyncio
async def test_selection_explanation_keeps_verification_redaction_and_reasoning(monkeypatch):
    event = {"run_id": str(uuid4()), "block": 0, "frame": 1}
    access = SimpleNamespace(subject_id=uuid4(), agent_id=uuid4(), context=Mock())
    verify, submit = AsyncMock(return_value="selected_state"), AsyncMock()
    monkeypatch.setattr(coach, "get_db_session_factory", Mock())
    monkeypatch.setattr(coach, "CoachBindings", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(coach, "reserve_request", AsyncMock())
    monkeypatch.setattr(coach, "selection_material", verify)
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    question = "请解释当前这一步"
    await coach.stream_turn(uuid4(), _turn(question, view_event=event), Mock(), access)
    verify.assert_awaited_once()
    sent = submit.await_args.kwargs
    assert sent["material_text"] == "selected_state" and event["run_id"] not in sent["model_task"]
    assert sent["redact_interactive"] and not sent["presentation_choices"]
    assert not sent["prefer_immediate_text"] and not sent["prefer_balanced_text"]
    assert "[[ui:" not in sent["model_task"] and question in sent["model_task"]
    assert "不代表已完成" in sent["model_task"]
    assert plan_presentation(_turn(question + "，再画一张图", view_event=event))
