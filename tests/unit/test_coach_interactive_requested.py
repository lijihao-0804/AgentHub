"""Exercise mixed public animations and user-supplied steps without a generated header."""

import json
from dataclasses import replace

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from packages.agent_runtime.turn_material import bind_turn_material
from packages.core.errors.exceptions import AgentHubError
from scripts.coach_interactive_blocks_eval import cases
from tests.unit.test_coach_presentation_inference import BODY, _case, _deltas, _metadata

SAMPLE = next(c for c in cases() if c["id"] == "b04")
QUESTION = SAMPLE["body"]["input_text"]


def plan(text, **extras):
    return plan_presentation(
        CoachTurn(input_text=text, client_token="b" * 32, presentation="interactive-v1", **extras)
    )


@pytest.mark.parametrize("mode", ["sync", "stream"])
@pytest.mark.parametrize("reason", ["stop", "length", "error", "refusal"])
@pytest.mark.parametrize(
    "header", ["", '[[ui:{"v":1,"blocks":[{"type":"animation","problem_id":1}]}]]\n']
)
@pytest.mark.asyncio
async def test_only_explicit_request_selects_layout_after_success(mode, reason, header):
    material = plan(QUESTION)
    assert json.loads(material.requested_view) == SAMPLE["expected"]
    assert json.loads(material.model_task.splitlines()[2]) == SAMPLE["expected"]["blocks"][1]
    assert "第一句直接讲解算法要点" in material.model_task
    assert "原题动画" not in material.model_task
    case = _case(mode, header + BODY, finish_reason=reason)
    case.graph.run.input_text = QUESTION
    with bind_turn_material(
        replace(
            case.material,
            model_task=material.model_task,
            presentation_choices=material.choices,
            view_problem_id=material.view_problem_id,
            requested_view=material.requested_view,
        )
    ):
        result = await case.graph.model(case.state)
    if reason == "length":
        assert result["failure_code"] == "MODEL_OUTPUT_TRUNCATED"
        assert "final_output" not in result
    else:
        assert result["final_output"] == BODY
    assert "".join(_deltas(case.graph)) == (BODY if mode == "stream" else "")
    assert "复习安排" not in repr(_metadata(case.graph))
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") == (
        SAMPLE["expected"] if reason == "stop" else None
    )


def test_public_catalog_and_literal_steps_are_not_bound_to_a_single_exercise():
    task = plan("先播放#1 两数之和原题动画，然后以步骤条显示流程：起点→遍历→校验→结束。高亮校验。")
    assert json.loads(task.requested_view)["blocks"] == [
        dict(type="animation", problem_id=1),
        dict(type="sequence", title="流程", items=["起点", "遍历", "校验", "结束"], active=2),
    ]
    with pytest.raises(AgentHubError):
        replace(_case("sync", BODY).material, requested_view=task.requested_view)


@pytest.mark.parametrize(
    "text",
    [
        QUESTION.replace("LRU", "LFU"),
        QUESTION.replace("读题、手推", "手推、手推"),
        QUESTION.replace("当前的手推", "不存在"),
        QUESTION.replace("读题", "<html>"),
        QUESTION.replace("读题", "https://example.org"),
        QUESTION.replace("读题", "a" * 33),
        QUESTION + "再做一张表",
        QUESTION.replace("原题动画", "自定义动画"),
        QUESTION.replace("LRU 缓存", "容量为9的LRU 缓存"),
        "仅用文字，" + QUESTION,
    ],
)
def test_do_not_bind_ambiguous_conflicting_or_unsafe_data(text):
    result = plan(text)
    assert result is None or result.requested_view is None
