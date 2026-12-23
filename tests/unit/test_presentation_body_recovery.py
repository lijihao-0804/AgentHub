"""Synthetic recovery boundaries for the interactive control line."""

from dataclasses import replace

import pytest

from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_interactive_d2 import UI, _check, _utf8_chunks
from tests.unit.test_coach_presentation_inference import _case, _deltas

RAW = '{"v":1,"blocks":[{"type":"animation","problem_id":146}]}'
OPEN = "[[ui:" + RAW
MARKER = OPEN + "]]"


@pytest.mark.parametrize("boundary", ["]]", "]\n", "\r\n"])
@pytest.mark.parametrize(
    "body",
    ["先比较。", "  HTTP uses headers.", "1. 先检查边界", "## Summary", "HTTP 是协议。"],
)
def test_recovery_at_every_split(boundary, body):
    text = OPEN + boundary + body + "\n下一行。"
    _check(text, body + "\n下一行。")


def test_blank_lines_and_later_controls_remain_private():
    _check(OPEN + "]\r\n\r\n \n正文", "\r\n \n正文")
    for start in (MARKER, OPEN + "]\n"):
        _check(start + "正文" + MARKER + "\n后文", "正文后文")
        _check(start + "正文" + MARKER.replace("ui:", "ＵＩ：") + "\n后文", "正文后文")
        _check(start + "正文[[ui:{", "正文")


@pytest.mark.parametrize("suffix", ["", "]", "]]"])
@pytest.mark.parametrize(
    "bad",
    [RAW[:-1], RAW + RAW, RAW.replace('"v":1', '"v":1,"v":1'), "{}", RAW + " "],
)
def test_unverified_object_never_recovers_inline_text(bad, suffix):
    _check("[[ui:" + bad + suffix + "正文", "")


@pytest.mark.parametrize(
    "bad",
    ['{"parts":{"a":1,"a":2}}', '{"result":NaN}', '{"n":1.0}', '{"a":1,"\\u0061":2}'],
)
def test_untrusted_inline_header_cannot_release_text_before_a_line_boundary(bad):
    _check("[[ui:" + bad + "]]内部片段\n可见正文", "可见正文")


@pytest.mark.parametrize(
    "fragment", ['"key":1', "]]", "[[ui:", "1.25", "PRIVATE", "null,", "##", "1.", "{", ""]
)
def test_ambiguous_prefix_stays_private(fragment):
    for start in (MARKER, OPEN + "]\n"):
        _check(start + fragment, "")


def test_immediate_release_and_normal_crlf():
    parser = PresentationParser(UI)
    assert parser.feed(MARKER) == ""
    assert parser.feed("先") == "先"
    assert parser.finish() == ""
    assert parser.choice is None
    _check(MARKER + "\r\n正文", "正文", RAW)
    _check(MARKER + " \n正文", "正文")
    _check(MARKER + "PRIVATE\n正文", "正文")


def test_recovery_preserves_indentation_and_respects_wire_budget():
    _check(OPEN + "]\n" + " " * 128 + "正文", " " * 128 + "正文")
    for size in (12_287, 12_288, 12_289):
        marker = MARKER.replace("{", "{" + " " * (size - len(MARKER)), 1)
        expected = "正文" if size < 12_288 else ""
        assert split_presentation(marker + "正文", UI) == (expected, None)
        parser = PresentationParser(UI)
        assert parser.feed(marker[:-1]) == ""
        assert parser.feed(marker[-1]) == ""
        assert parser.feed("正文") + parser.finish() == expected
        assert parser.choice is None


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["]]", "]\n"])
async def test_graph_uses_same_unselectable_body(boundary):
    body = "## Summary\n正文。"
    text = OPEN + boundary + body
    case = _case("stream", text, chunks=list(_utf8_chunks(text)))
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == body
    assert result["messages"][-1].content == body
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") is None
