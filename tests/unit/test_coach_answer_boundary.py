"""Body recovery must not promote malformed components, empty output or private data."""

from dataclasses import replace

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_interactive_d2 import RAW, UI, _check
from tests.unit.test_coach_presentation_inference import USAGE, _case, _deltas, _metadata


@pytest.mark.parametrize(
    ("header", "answer"),
    [
        ("[[ui:none]]", "答案是42"),
        ("[[ui:none]]", "answer\nsecond"),
        ("[[ui:none]]", "0"),
        ("[[ui:none]]", " **先确认**，再测量。"),
        ("[[ui:none]]", "👩‍💻"),
        ('[[ui:{"unexpected":"PRIVATE"}]]', "先对齐两个窗口。"),
        ("[[ui:" + RAW + "]\n", "**现象**和原因要分开。"),
        ("[[ui:" + RAW + "\r\n", "- 先看客观证据。"),
        ("[[ui:" + RAW + "]\n", "~~~python\nprint(42)\n~~~"),
    ],
)
def test_unambiguous_body_survives_every_split_without_granting_a_view(header, answer):
    _check(header + answer, answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("choices", [UI, ("lru_cache",)])
@pytest.mark.parametrize("marker", ["[[view:none]]", "[[view:lru_cache]]"])
async def test_legacy_control_without_linebreak_never_eats_the_body(choices, marker):
    body = "先核实时间窗口。" * 18
    raw = marker + body
    case = _case("stream", raw, chunks=list(raw))
    with bind_turn_material(replace(case.material, presentation_choices=choices)):
        result = await case.graph.model(case.state)
    assert result["final_output"] == "".join(_deltas(case.graph)) == body
    assert "presentation_v1" not in _metadata(case.graph)
    assert not case.graph.service._append_step.await_args.kwargs.get("coach_view")


@pytest.mark.parametrize("mode", ["sync", "stream"])
@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("[[ui:none]]", "CONTROL_NO_BODY"),
        ('[[ui:{"private":"PRIVATE', "CONTROL_NO_BODY"),
        ("[[ui:none]]\n\u200b", "CONTROL_NO_BODY"),
        ("\u200b\ufeff", "NO_VISIBLE_TEXT"),
    ],
)
@pytest.mark.asyncio
async def test_failure_metadata_retains_usage_and_fixed_reason_without_body(mode, raw, reason):
    case = _case(mode, raw)
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    meta = _metadata(case.graph)
    assert result["failure_code"] == "AGENT_MODEL_EMPTY_RESPONSE"
    assert meta["empty_reason"] == reason and meta["output_tokens"] == USAGE.output_tokens
    assert "PRIVATE" not in repr((meta, result))
    assert not _deltas(case.graph) and len(case.requests) == 1


@pytest.mark.parametrize("value", ["PRIVATE", "NO_VISIBLE_TEXT\nPRIVATE", [], {}, 0, None])
def test_empty_reason_rejects_non_enumerated_fields(value):
    assert _safe_step_metadata({"empty_reason": value}) == {}


@pytest.mark.parametrize("kind", ["交互柱状图", "可交互的表格", "动态流程图", "交互式步骤条"])
def test_caption_length_is_not_a_veto_on_a_requested_view(kind):
    def plan(text):
        return plan_presentation(
            CoachTurn(input_text=text, client_token="f" * 32, presentation="interactive-v1")
        )

    assert plan(f"用一张{kind}描述这些记录，并用一句话总结。") is not None
    assert plan(f"不要使用一张{kind}，用一句话总结。") is None
    assert plan(f"用一张{kind}描述这些记录。改主意了，请只用文字回答。") is None
