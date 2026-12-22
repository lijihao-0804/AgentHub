"""Interactive framing is transport-only and never grants a UI by itself."""

import codecs
import json
from collections.abc import Iterable, Iterator
from dataclasses import replace
from itertools import cycle
from uuid import uuid4

import pytest

from packages.agent_runtime.interactive import resolve_interactive
from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata

UI = ("interactive_v1",)
RAW = '{"v":1,"blocks":[{"type":"example","kind":"array","input":[0,-1,2]}]}'
BODY = "  正文🌳\r\n第二行\t"


def _stream(chunks: Iterable[str]) -> tuple[str, str | None]:
    parser = PresentationParser(UI)
    output = [parser.feed(chunk) for chunk in chunks]
    output.append(parser.finish())
    assert parser.finish() == ""
    return "".join(output), parser.choice


def _check(text: str, body: str, choice: str | None = None) -> None:
    assert split_presentation(text, UI) == (body, choice)
    assert _stream(text) == (body, choice)
    for i in range(len(text) + 1):
        assert _stream(("", text[:i], "", text[i:])) == (body, choice)


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize("leading", ["", " \t", "\r\n\n\u3000"])
def test_exact_raw_choice_and_first_line_only(leading, ending):
    for raw in (RAW, r'{"x":"a b\"中]]\u0041"}', '{"v":2,"blocks":[]}', '{"v": 1}'):
        _check(f"{leading}[[ui:{raw}]]{ending}{BODY}", BODY, raw)
    _check(f"{leading}[[ui:none]]{ending}{BODY}", BODY)


@pytest.mark.parametrize(
    "suffix",
    ["none]] ", "tree]]", "{}]] tail", " {}]]", "{}]]\r\r"],
)
def test_malformed_header_never_leaks(suffix):
    _check(" \n[[ui:" + suffix + "\n" + BODY, BODY)


def test_newline_is_required_and_eof_is_final():
    parser = PresentationParser(UI)
    for chunk in (" \r", "\n[[ui", ":", RAW, "]]", "\r"):
        assert parser.feed(chunk) == ""
        assert parser.choice is None
    assert parser.finish() == ""
    assert parser.feed("\n" + BODY) == "\n" + BODY
    assert parser.choice is None
    _check("[[ui:" + RAW + "]]", "")


@pytest.mark.parametrize("text", ["", "\t ", "[", "\n[[view:tree]]\n", "答\n[[user]]\n"])
def test_plain_text_is_literal(text):
    _check(text, text)


def test_mismatch_released_before_newline():
    parser = PresentationParser(UI)
    assert parser.feed("\r\n  [[u") == ""
    assert parser.feed("ser") == "\r\n  [[user"
    assert parser.feed("]]") == "]]"
    assert parser.finish() == ""


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_limit_counts_characters_including_line_ending(ending):
    padding = 12_288 - len('[[ui:{"x":""}]]' + ending)
    for extra in (0, 1):
        raw = '{"x":"' + "树" * (padding + extra) + '"}'
        text = f"[[ui:{raw}]]{ending}{BODY}"
        expected = (BODY, None if extra else raw)
        assert split_presentation(text, UI) == expected
        assert _stream(text) == expected
        assert _stream((text[:12_287], text[12_287:])) == expected


def test_oversized_header_discards_to_lf_without_rearming():
    parser = PresentationParser(UI)
    assert parser.feed(" " * 100_000 + "[[ui:") == ""
    for _ in range(20):
        assert parser.feed("x" * 100_000) == ""
    assert parser.feed("]]\r") == ""
    assert parser.feed("\n" + BODY) == BODY
    assert parser.choice is None
    assert parser.finish() == ""
    assert split_presentation("[[ui:" + "x" * 100_000, UI) == ("", None)


class _String(str):
    pass


@pytest.mark.parametrize(
    "choices", [("tree", *UI), UI * 2, list(UI), (_String(UI[0]),), ("interactive-v1",)]
)
def test_only_exact_mode_activates(choices):
    text = "[[ui:{}]]\n" + BODY
    assert split_presentation(text, choices) == (text, None)
    with pytest.raises(AgentHubError):
        TurnMaterial(uuid4(), "", "task", choices)


def test_problem_binding_optional_and_private():
    assert TurnMaterial(uuid4(), "", "task", UI).view_problem_id is None
    material = TurnMaterial(uuid4(), "", "task", UI, view_problem_id=146)
    assert material.view_problem_id == 146
    assert "view_problem_id" not in repr(material)
    with pytest.raises(AgentHubError):
        TurnMaterial(uuid4(), "data", None, UI)


@pytest.mark.parametrize("problem", [True, False, 0, -1, 1.0, "1"])
def test_strict_problem_id(problem):
    with pytest.raises(AgentHubError) as exc:
        TurnMaterial(uuid4(), "", "task", UI, problem)
    assert exc.value.code == "TURN_MATERIAL_INVALID"


@pytest.mark.parametrize("choices", [(), ("tree",), ("logic_1",)])
def test_no_problem_binding_in_legacy_modes(choices):
    with pytest.raises(AgentHubError):
        TurnMaterial(uuid4(), "", "task", choices, 146)


TABLE = {
    "type": "table",
    "title": "访问记录",
    "columns": ["操作", "键"],
    "rows": [['读取 "甲"', 3], ["写入乙", 8]],
}
BARS = {"type": "bars", "title": "余额变化", "labels": ["甲", "乙"], "values": [-999999, 0]}
SEQUENCE = {"type": "sequence", "title": "处理次序", "items": ["读取", "写入"], "active": 1}
ANIMATION = {"type": "animation", "problem_id": 146}
EXAMPLE = {"type": "example", "kind": "binary_search", "input": [-1, 0, 8], "target": 8}


def _compose(*blocks: dict) -> str:
    return json.dumps({"v": 1, "blocks": blocks}, ensure_ascii=False, separators=(",", ":"))


def _utf8_chunks(text: str) -> Iterator[str]:
    """Decode irregular transport fragments, including split multibyte characters."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    data = text.encode("utf-8")
    offset = 0
    for width in cycle((1, 2, 1, 7, 13, 3, 1, 19)):
        yield decoder.decode(data[offset : offset + width])
        offset += width
        if offset >= len(data):
            yield decoder.decode(b"", final=True)
            break


@pytest.mark.parametrize(
    "blocks",
    [
        [TABLE, ANIMATION, BARS, SEQUENCE],
        [SEQUENCE, EXAMPLE, BARS, TABLE],
        [BARS, TABLE, {**BARS, "values": [-4, -6]}],
    ],
)
def test_preserve_composition_order_and_nested_row_delimiters_at_every_split(blocks):
    raw = _compose(*blocks)
    text = f"\r\n \t[[ui:{raw}]]\r\n{BODY}"
    _check(text, BODY, raw)
    assert _stream(_utf8_chunks(text)) == (BODY, raw)
    assert resolve_interactive(raw, None) == {"v": 1, "blocks": blocks}


@pytest.mark.parametrize(
    "nested",
    [
        "[[ui:none]]",
        f"[[ui:{_compose(ANIMATION)}]]",
        "[[view:tree]]",
        "前缀}]]后缀",
    ],
)
def test_nested_marker_in_cell_never_becomes_an_independent_selection(nested):
    table = {**TABLE, "rows": [[nested, 3]]}
    raw = _compose(SEQUENCE, table, ANIMATION)
    _check(f"[[ui:{raw}]]\n{BODY}", BODY, None if "[[ui:" in nested else raw)
    assert resolve_interactive(raw, 146) is None


def test_two_controls_on_one_line_cannot_be_rescued_as_a_valid_choice():
    first, second = _compose(TABLE, BARS), _compose(ANIMATION)
    text = f"[[ui:{first}]][[ui:{second}]]\r\n{BODY}"
    body, choice = _stream(_utf8_chunks(text))
    assert split_presentation(text, UI) == (body, choice)
    assert body == BODY
    assert resolve_interactive(choice, 146) is None


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize("length", [12_287, 12_288, 12_289])
def test_composed_line_limit_with_nested_arrays_and_split_terminator(ending, length):
    row = ["树" * 64] * 5
    table = {**TABLE, "columns": list("甲乙丙丁戊"), "rows": [row] * 8}
    compact = _compose(table, table, table, table)
    gap = length - len(f"[[ui:{compact}]]{ending}")
    assert gap > 0
    raw = "{" + " " * gap + compact[1:]
    marker = f"[[ui:{raw}]]{ending}"
    assert len(marker) == length
    later = BODY
    expected = (later, raw if length <= 12_288 else None)
    assert split_presentation(marker + later, UI) == expected
    assert _stream(_utf8_chunks(marker + later)) == expected
    assert _stream((marker[:-2], marker[-2], marker[-1] + later)) == expected
    assert _stream((marker[:-1],)) == ("", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["valid", "overflow", "nested", "invalid_last"])
async def test_model_stream_hides_composed_line_until_final_response(variant):
    blocks = [TABLE, ANIMATION, SEQUENCE, BARS]
    if variant == "nested":
        blocks[0] = {**TABLE, "rows": [["[[ui:none]]", 3]]}
    if variant == "invalid_last":
        blocks[-1] = {**BARS, "values": [-2, False]}
    raw = _compose(*blocks)
    if variant == "overflow":
        raw = "{" + " " * 12_288 + raw[1:]
    chunks = [*_utf8_chunks("\n \t[[ui:" + raw + "]]"), "\r", "\n先读", "取甲。", "\n再写入乙。"]
    body = "先读取甲。\n再写入乙。"
    case = _case("stream", "".join(chunks), chunks=chunks)
    material = replace(case.material, presentation_choices=UI, view_problem_id=146)
    with bind_turn_material(material):
        result = await case.graph.model(case.state)
    assert _deltas(case.graph) == ["先读", "取甲。", "\n再写入乙。"]
    assert result["final_output"] == body
    assert "[[ui:" not in repr(result)
    assert "coach_view" not in _metadata(case.graph)
    expected = {"v": 1, "blocks": blocks} if variant == "valid" else None
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") == expected


_PRIVATE = _compose({**TABLE, "title": "PRIVATE"}, BARS)
_MARKER = f"[[ui:{_PRIVATE}]]"
_LEAKS = [
    "[[ui\n:" + _PRIVATE + "]]",
    "[[ui " + _PRIVATE + "]]",
    "```json\n[[ui:none]]\n" + _MARKER + "\n```",
    "\ufeff" + _MARKER,
    "\n \ufeff \t" + _MARKER,
    "[[ui:" + json.dumps(json.loads(_PRIVATE), indent=2, ensure_ascii=False) + "]]",
    "[[ui:\r\n" + _PRIVATE + "\r\n]]",
    _MARKER + "\r\n" + _MARKER,
    "[[ui:none]]\n\n  " + _MARKER,
    "```json\n" + _MARKER + "\n```",
    "~~~\r\n" + _MARKER + "\r\n~~~",
    "```" + _MARKER + "```",
    '[[ui:{"x":' + _MARKER + '\n,"secret":"PRIVATE"}]]',
    _MARKER + "\n[[ui:" + "x" * 12_300 + "\nPRIVATE]]",
]


@pytest.mark.parametrize("control", _LEAKS)
def test_controls_never_leak_or_rearm_across_splits(control):
    text = control + "\r\n" + BODY
    if len(text) < 1000:
        _check(text, BODY)
    else:
        assert split_presentation(text, UI) == _stream(text) == (BODY, None)
    assert _stream(_utf8_chunks(text)) == (BODY, None)


@pytest.mark.parametrize("tail", ["[[ui", "[[ui:", "[[ui:none", "[[ui:{}]", _MARKER, _MARKER[:-2]])
def test_unterminated_control_suppresses_unknown_tail_and_invalidates_first(tail):
    text = _MARKER + "\n正文\n" + tail
    _check(text, "正文\n")
    if not tail.endswith(("]]", "[[ui")):
        _check(text + "\nPRIVATE\n更多残片", "正文\n")


@pytest.mark.parametrize("control", _LEAKS)
@pytest.mark.asyncio
async def test_private_control_absent_from_real_model_deltas_and_final(control):
    text = control + "\n" + BODY
    case = _case("stream", text, chunks=list(_utf8_chunks(text)))
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == BODY
    assert "PRIVATE" not in repr(result)
    assert case.graph.service._append_step.await_args.kwargs.get("coach_view") is None


def test_plain_markdown_and_quoted_delimiters_keep_their_text():
    _check("```python\nprint(1)\n```\n正文", "```python\nprint(1)\n```\n正文")
    text = "`x`" + "树" * 13_000
    assert _stream(text) == (text, None)
    raw = _compose({**TABLE, "title": 'a"b' + chr(92) + "c}"})
    _check(f"[[ui:{raw}]]\n正文", "正文", raw)


def test_late_private_control_revokes_prior_view_without_erasing_public_prose():
    _check(_MARKER + "\n前文\n  " + _MARKER + "\n后文", "前文\n后文")
    _check("正文" + _MARKER + "\n后文", "正文后文")
