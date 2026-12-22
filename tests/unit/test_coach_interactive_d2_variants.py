"""Noncanonical UI markers are private, never a second spelling for selection."""

from dataclasses import replace

import pytest

from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.agent_runtime.turn_material import bind_turn_material
from tests.unit.test_coach_interactive_d2 import BODY, UI, _check, _stream, _utf8_chunks
from tests.unit.test_coach_presentation_inference import _case, _deltas

RAW = '{"v":1,"blocks":[{"type":"example","kind":"sliding_window","input":"D2sample"}]}'
VALID = f"[[ui:{RAW}]]\n"
VARIANTS = (
    "[[UI:",
    "[[Ui:",
    "[[ui：",
    "[[u\ni:",
    "[[ui\u200b:",
    "[[\ufeffu\u200di\u2060:",
    "[ \r\n[\tU i ：",
    "［［ＵＩ：",
    "【【ui：",
)


@pytest.mark.parametrize("prefix", VARIANTS)
def test_variant_suppressed_at_every_split_and_revokes_earlier_view(prefix):
    marker = prefix + RAW + "]]\r\n"
    _check(marker + BODY, BODY)
    _check(VALID + "前文\n" + marker + BODY, "前文\n" + BODY)
    _check(marker[:-3], "")
    _check(marker + VALID + BODY, BODY)


@pytest.mark.parametrize("prefix", VARIANTS)
@pytest.mark.asyncio
async def test_variant_kept_out_of_stream_final_and_transcript(prefix):
    text = prefix + RAW + "]]\n" + BODY
    case = _case("stream", text, chunks=list(_utf8_chunks(text)))
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == BODY
    assert "D2sample" not in repr(result)
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") is None


@pytest.mark.parametrize(
    "text",
    [
        "中文【界面】和英文 UI: layout。［注］",
        "列表 [[1, 2], [3, 4]]，参考 [[User]] 和 [[UI 设计]]。",
        "Use [UI](guide.md) and [UI][ref].\n\n[ref]: ./guide.md",
        "  - [ ] UI review\n  - [x] 中英文\n",
        "~~~python\nvalues = [[u, i], [x, y]]\n~~~\n",
        "[[UI]]、[[u\u200bi组件]]、[[u\ninvalid]]、[ [unknown] ]",
        '正文 [\n  ["ui", "title"]\n]，结束。',
    ],
)
def test_literal_prose_markdown_and_similar_prefixes(text):
    _check(text, text)
    _check(VALID + text, text, RAW)


def test_only_interactive_parser_filters_variants():
    text = "[[UI:" + RAW + "]]\n" + BODY
    for choices in ((), ("tree",), ("logic_1",)):
        assert split_presentation(text, choices) == (text, None)


def test_split_padded_prefix_is_bounded_and_does_not_rearm():
    parser = PresentationParser(UI)
    assert parser.feed("[[U") == ""
    for _ in range(16):
        assert parser.feed("\u200b" * 8192) == ""
    assert parser.feed("I:" + RAW + "]]\n" + BODY) + parser.finish() == BODY
    assert parser.choice is None


def test_mixed_brackets_fences_overlap_and_unclosed_multiline_variants():
    for start, end in (("［［ＵＩ：", "］］"), ("【【Ui:", "】】")):
        _check("~~~json\n" + start + RAW + end + "\n~~~\n" + BODY, BODY)
        _check("[" + start + RAW + end + "\n" + BODY, "[" + BODY)
    text = "[[u\ni：" + RAW.replace('"blocks":', '"blocks":\n') + "\n残片"
    assert _stream(_utf8_chunks(text)) == split_presentation(text, UI) == ("", None)
