"""Only recover independent prose after a strictly complete, unselectable UI object."""

from dataclasses import replace

import pytest

from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_interactive_d2 import UI, _check, _stream, _utf8_chunks
from tests.unit.test_coach_interactive_d2_trace import RAW, _long_trace
from tests.unit.test_coach_presentation_inference import _case, _deltas

BODY = "  先比较两个区间的边界。\n第二行可以包含 Markdown **重点**。"


@pytest.mark.parametrize("suffix", ["", "]"])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.asyncio
async def test_missing_closer_recovers_only_chinese_body(suffix, ending):
    header = f"[[ui:{RAW}{suffix}{ending}"
    text = header + BODY
    _check(text, BODY)
    parser = PresentationParser(UI)
    for delta in _utf8_chunks(header):
        assert parser.feed(delta) == ""
        assert parser.choice is None
    assert parser.feed("  ") == ""
    assert parser.feed("先") == "  先"
    assert parser.feed(BODY[3:]) + parser.finish() == BODY[3:]
    assert parser.choice is None

    case = _case("stream", text, chunks=list(_utf8_chunks(text)))
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == BODY
    assert "PRIVATE" not in repr(result)
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") is None


@pytest.mark.parametrize(
    "bad",
    [
        RAW[:-1],
        RAW.replace('"frames":[', '"frames":[\n'),
        RAW.replace("PRIVATE", "[[ui:none]]"),
        RAW.replace('"v":1', '"v":1,"v":1'),
        RAW.replace('"active":3', '"active":false'),
        RAW.replace('"active":3', '"active":'),
        RAW + " ]",
        RAW + "] ",
        RAW + "]}",
        RAW + RAW,
        "{}",
        "none",
    ],
)
def test_invalid_object_or_suffix_cannot_release_private_continuation(bad):
    text = f"[[ui:{bad}\n中文私有残片"
    assert _stream(text) == split_presentation(text, UI) == ("", None)


@pytest.mark.parametrize("tail", ["", "\r", "\n \t", "\n]]", '\n"caption":', "\n[[ui:", "\n{"])
def test_non_prose_never_releases_tail(tail):
    text = "[[ui:" + RAW + "]" + tail
    if tail.strip():
        text += "PRIVATE\n中文残片"
    _check(text, "")


def test_missing_close_does_not_rearm_or_skip_length_limit():
    hidden = f"[[ui:{RAW}]]\n"
    _check(f"[[ui:{RAW}]\n正文\n{hidden}后文", "正文\n后文")
    for size in (12_288, 12_289):
        raw = _long_trace(size + 1, "\n")
        header = "[[ui:" + raw + "]\n"
        assert len(header) == size
        expected = (BODY if size == 12_288 else "", None)
        assert (
            _stream(_utf8_chunks(header + BODY))
            == split_presentation(header + BODY, UI)
            == expected
        )
