"""Synthetic transport checks for private UI headers and visible prose."""

from dataclasses import replace

import pytest

from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_interactive_d2 import UI, _check, _utf8_chunks
from tests.unit.test_coach_interactive_d2_trace import MARKER, RAW
from tests.unit.test_coach_presentation_inference import _case, _deltas

BODY = "逐步比较。\r\n再看结果。"
VARIANTS = (
    "[[ui=" + RAW + "]]",
    "【【ＵＩ＝ " + RAW + "】】",
    "[[ui﹦\n" + RAW + "]]",
    "[[ui｛" + RAW[1:-1] + "｝]]",
    "[[u\ufe00i:" + RAW + "]]",
    "[[ui\U000e0100:" + RAW + "]]",
    "[\u3164[ui:" + RAW + "]]",
)


@pytest.mark.parametrize("marker", VARIANTS)
def test_private_variant_cannot_select_leak_or_keep_previous_choice(marker):
    _check(marker + "\r\n" + BODY, BODY)
    _check(MARKER + "\n前文\n" + marker + "\n" + BODY, "前文\n" + BODY)
    _check(marker[:-4], "")


def test_same_line_noncanonical_repeat_invalidates_the_header():
    _check(MARKER + MARKER.replace("ui:", "UI:") + "\n" + BODY, BODY)


@pytest.mark.parametrize("fragment", ['{"x":1｝', '｛"x":1}'])
def test_mixed_width_braces_cannot_release_a_truncated_continuation(fragment):
    _check("[[ui:" + fragment + "]]\nPRIVATE", "")


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_language_fence_after_hidden_control_is_visible_even_at_eof(fence):
    hidden = fence + "json\n" + MARKER + "\n"
    code = fence + "python"
    _check(hidden + code, code)
    code += "\r\nprint(1)\n" + fence
    _check(hidden + code, code)
    _check(hidden + fence + "  \r\n" + BODY, BODY)


def test_ordinary_comparison_and_links_survive_after_real_header():
    body = "比较 [[ui == item]]、[[ui=1]] 与 [[UI 设计]]。\n代码 [[u, i]]"
    _check(MARKER + "\n" + body, body, RAW)


@pytest.mark.asyncio
async def test_variant_deltas_and_final_agree_without_private_payload():
    text = MARKER + "\n前文\n" + VARIANTS[0] + "\n" + BODY
    case = _case("stream", text, chunks=list(_utf8_chunks(text)))
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == "前文\n" + BODY
    assert "PRIVATE" not in repr(result)
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") is None
