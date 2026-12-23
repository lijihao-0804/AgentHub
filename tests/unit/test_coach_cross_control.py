"""A private header cannot escape by switching presentation protocols."""

import pytest

from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from tests.unit.test_coach_presentation_inference import TASK, USAGE, _case, _deltas, _metadata

pytestmark = pytest.mark.asyncio

BODY = "先保留两项。\n\n- 第二步只修改右端点。"
VIEW = "[[view:binary_search]]"
UI = '[[ui:{"v":1,"blocks":[{"type":"animation","problem_id":1}]}]]'
LONG_VIEW = "[[view:" + "x" * 131_072 + "]]"
LONG_UI = '[[ui:{"padding":"' + "x" * 131_072 + '"}]]'


def _fragment(header):
    # Split the opener byte by byte, cross both parser limits, and include
    # the first body character in the same delta as the line terminator.
    yield from header[:8]
    for start in range(8, len(header), 4093):
        yield header[start : start + 4093]
    yield "\r"
    yield "\n" + BODY[0]
    yield BODY[1:]


def _assert_text(case, result, mode, expected):
    streamed = "".join(_deltas(case.graph))
    # Report sizes without expanding the entire adversarial header on failure.
    stream_size = len(streamed)
    final_size = len(result["final_output"])
    assert stream_size == (len(expected) if mode == "stream" else 0)
    assert streamed == (expected if mode == "stream" else "")
    assert final_size == len(expected)
    assert result["final_output"] == result["model_response"].content == expected
    assert result["messages"][-1].content == result["turn_transcript"][-1].content == expected
    assert result["model_response"].usage == USAGE
    assert result["usage_records"][0]["usage"]["total_tokens"] == USAGE.total_tokens
    assert "presentation_v1" not in _metadata(case.graph)
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") is None


@pytest.mark.parametrize("mode", ["stream", "sync"])
@pytest.mark.parametrize(
    ("choices", "veto", "header"),
    [
        pytest.param(("interactive_v1",), False, VIEW, id="interactive-gets-view"),
        pytest.param((), True, VIEW, id="text-veto-gets-view"),
        pytest.param(("binary_search",), False, UI, id="teaching-gets-ui"),
        pytest.param(("logic_1",), False, UI, id="code-gets-ui"),
        pytest.param(("binary_search",), False, LONG_VIEW, id="oversized-view"),
        pytest.param(("interactive_v1",), False, LONG_VIEW, id="interactive-gets-oversized-view"),
        pytest.param(("interactive_v1",), False, LONG_UI, id="oversized-ui"),
        pytest.param(("binary_search",), False, LONG_UI, id="teaching-gets-oversized-ui"),
    ],
)
async def test_coach_suppresses_wrong_protocol_and_oversized_headers(mode, choices, veto, header):
    case = _case(mode, header + "\r\n" + BODY, chunks=_fragment(header))
    material = TurnMaterial(
        case.graph.run.id, "", TASK, presentation_choices=choices, redact_interactive=veto
    )
    with bind_turn_material(material):
        result = await case.graph.model(case.state)
    assert len(case.requests) == 1
    assert case.requests[0].messages[-1].content == TASK
    _assert_text(case, result, mode, BODY)


@pytest.mark.parametrize("mode", ["stream", "sync"])
@pytest.mark.parametrize(
    "header", [VIEW, UI, LONG_VIEW, LONG_UI], ids=["view", "ui", "long-view", "long-ui"]
)
async def test_unbound_chat_preserves_literal_headers(mode, header):
    raw = header + "\r\n" + BODY
    case = _case(mode, raw, chunks=_fragment(header))
    result = await case.graph.model(case.state)
    assert len(case.requests) == 1
    assert case.requests[0].messages[-1].content == "question"
    _assert_text(case, result, mode, raw)
