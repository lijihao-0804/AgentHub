"""Interactive framing is transport-only and never grants a UI by itself."""

from collections.abc import Iterable
from uuid import uuid4

import pytest

from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.agent_runtime.turn_material import TurnMaterial
from packages.core.errors.exceptions import AgentHubError

UI = ("interactive_v1",)
RAW = '{"v":1,"blocks":[{"type":"example","kind":"array","input":[0,-1,2]}]}'
BODY = "  正文🌳\r\n[[ui:none]]\n第二行\t"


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
    ["", "none", "none]] ", "tree]]", "{}]", "{}]] tail", " {}]]", "{}]]\r\r"],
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


@pytest.mark.parametrize("text", ["", "\t ", "[", " [[ui", "\n[[view:tree]]\n", "答\n[[ui:{}]]\n"])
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
