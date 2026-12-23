"""Synthetic Coach output through the model node, with no provider or database."""

from dataclasses import replace

import pytest

from packages.agent_runtime.events import AgentEventType
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_interactive_d2 import UI, _utf8_chunks
from tests.unit.test_coach_presentation_inference import USAGE, _case, _deltas, _metadata

VIEW = ("lru_cache",)
TEACHING = "[[view:lru_cache]]"
MARKER = '[[ui:{"v":1,"blocks":[{"type":"animation","problem_id":146}]}]]'
PROSE = "  先读键 1。🌳\r\n再插入键 3。\t"
JOINED = "👩‍💻先检查边界，再看结果。"


def _fragments(raw, transport):
    if transport == "characters":
        return list(raw)
    if transport == "utf8":
        return list(_utf8_chunks(raw))
    return [raw]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["sync", "whole", "characters", "utf8"])
@pytest.mark.parametrize(
    ("choices", "raw", "body", "selected"),
    [
        pytest.param(UI, MARKER + "\n17", "17", True, id="numeric-answer"),
        pytest.param(UI, MARKER + "\r\n" + PROSE, PROSE, True, id="unicode-crlf"),
        pytest.param(UI, MARKER + "先看键。", "先看键。", False, id="inline-prose"),
        pytest.param(UI, MARKER[:-1] + "\n先看键。", "先看键。", False, id="missing-close"),
        pytest.param(UI, "[[ui:none]]\n[0,1]", "[0,1]", False, id="literal-array"),
        pytest.param(UI, "先看键。\n" + MARKER, "先看键。\n", False, id="trailing-control"),
        pytest.param(VIEW, TEACHING + "\r\n" + PROSE, PROSE, True, id="teaching"),
        pytest.param(VIEW, "[[view:none]]\n0", "0", False, id="zero"),
        pytest.param(UI, MARKER, "", False, id="control-eof"),
        pytest.param(UI, MARKER + "\n", "", False, id="control-lf"),
        pytest.param(UI, MARKER + "\r\n \t", " \t", False, id="blank-body"),
        pytest.param(UI, MARKER + "\n[[ui:none]]\n", "", False, id="controls-only"),
        pytest.param(UI, "[[ui:none]]", "", False, id="none-eof"),
        pytest.param(UI, MARKER[:-5], "", False, id="truncated-object"),
        pytest.param(VIEW, TEACHING + "\n", "", False, id="teaching-only"),
        pytest.param(VIEW, "[[view:none]]\r\n", "", False, id="teaching-none"),
        pytest.param(UI, MARKER + "\n" + JOINED, JOINED, True, id="ui-joined-emoji"),
        pytest.param(VIEW, TEACHING + "\n" + JOINED, JOINED, True, id="view-joined-emoji"),
        *[
            pytest.param(
                choices, header + "\n" + char, "", False, id=f"{name}-only-U{ord(char):04X}"
            )
            for name, choices, header in (("ui", UI, MARKER), ("view", VIEW, TEACHING))
            for char in ("\u200b", "\ufeff", "\u2060")
        ],
    ],
)
async def test_control_and_answer_matrix(transport, choices, raw, body, selected):
    mode = "sync" if transport == "sync" else "stream"
    case = _case(mode, raw, chunks=_fragments(raw, transport))
    material = replace(
        case.material, presentation_choices=choices, view_problem_id=146 if choices == UI else None
    )
    with bind_turn_material(material):
        result = await case.graph.model(case.state)

    assert len(case.requests) == 1
    assert "".join(_deltas(case.graph)) == (body if mode == "stream" else "")
    assert result["messages"][-1].content == result["turn_transcript"][-1].content == body
    assert [record["usage"]["total_tokens"] for record in result["usage_records"]] == [
        USAGE.total_tokens
    ]
    metadata = _metadata(case.graph)
    assert metadata["input_tokens"] == USAGE.input_tokens
    assert metadata["output_tokens"] == USAGE.output_tokens
    assert metadata["cached_tokens"] == USAGE.cached_tokens
    step = case.graph.service._append_step.await_args.kwargs
    assert metadata.get("presentation_v1") == (
        "lru_cache" if selected and choices == VIEW else None
    )
    if selected and choices == UI:
        assert step["coach_view"]["blocks"] == [{"type": "animation", "problem_id": 146}]
    else:
        assert step.get("coach_view") is None

    if body.strip():
        assert step["status"] == "SUCCEEDED"
        assert result.get("failure_code") is None
        assert result["final_output"] == body
    else:
        assert step["status"] == "FAILED"
        assert metadata["error_code"] == result["failure_code"] == "AGENT_MODEL_EMPTY_RESPONSE"
        assert not result.get("final_output")
        assert all(
            call.args[0] != AgentEventType.MESSAGE_COMPLETED
            for call in case.graph._emit.await_args_list
        )
