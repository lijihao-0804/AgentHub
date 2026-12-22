"""Offline wire examples for one-shot presentation selection."""

from collections.abc import Iterable

import pytest

from packages.agent_runtime.presentation import PresentationParser, split_presentation

CHOICES = ("lru_cache", "tree")
BODY = "  先看节点。🌳\r\n\n第二行\t "


def _stream(chunks: Iterable[str], choices: tuple[str, ...]) -> tuple[str, str | None]:
    parser = PresentationParser(choices)
    output = [parser.feed(chunk) for chunk in chunks]
    output.append(parser.finish())
    assert parser.finish() == ""
    return "".join(output), parser.choice


def _check(text: str, body: str, choice: str | None, choices: tuple[str, ...] = CHOICES):
    expected = (body, choice)
    assert split_presentation(text, choices) == expected
    assert _stream(text, choices) == expected  # one character per delta
    for i in range(len(text) + 1):
        assert _stream(("", text[:i], "", text[i:], ""), choices) == expected


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize("kind", [*CHOICES, "none", "graph", "unknown"])
def test_exact_first_line_at_every_split(kind, ending):
    _check(f"[[view:{kind}]]{ending}{BODY}", BODY, kind if kind in CHOICES else None)


@pytest.mark.parametrize("body", ["", " \t\r\n"])
def test_header_is_not_body_and_selection_alone_does_not_prove_success(body):
    _check("[[view:tree]]\n" + body, body, "tree")


@pytest.mark.parametrize("kind", ["", " tree", "tree ", "TREE", "tree:1", "树", "t\u200bree"])
def test_invalid_control_value_hidden_without_selection(kind):
    _check(f"[[view:{kind}]]\n{BODY}", BODY, None, (kind, "tree"))


@pytest.mark.parametrize(
    "text",
    [
        "",
        BODY,
        "[",
        "[[view:",
        "[[view:tree]]",
        "[[view:tree]]\r",
        "[[view:tree]]\r正文",
        "[[view:tree]\n正文",
        "[[view:tree]] 同行正文\n",
        "[[view:tree]][[view:lru_cache]]\n",
        "[[View:tree]]\n",
        " [[view:tree]]\n",
        "\ufeff[[view:tree]]\n",
        "\n[[view:tree]]\n",
        "解释\n[[view:tree]]\n正文",
        "~~~text\n[[view:tree]]\n~~~",
        "> [[view:tree]]\n",
        "[[view:tree]]\u2028正文",
    ],
)
def test_literal_prose_and_incomplete_headers(text):
    _check(text, text, None)


def test_same_line_catalog_echo_exposes_only_the_heading_without_a_view():
    heading = "#283 移动零·数组双指针\r\n" + BODY
    raw = "[[view:array]] " + heading
    _check(raw, heading, None, ("array",))
    _check(raw, raw, None, ())
    _check(raw, raw, None, ("tree",))


def test_empty_choices_never_delay_or_strip_text():
    parser = PresentationParser(())
    chunks = ["", "[[", "view:tree]]", "\r", "\n", BODY]
    for chunk in chunks:
        assert parser.feed(chunk) == chunk
    assert parser.finish() == ""
    assert parser.choice is None
    _check("".join(chunks), "".join(chunks), None, ())


@pytest.mark.parametrize("first", ["tree", "none", "unknown"])
def test_body_cannot_override_or_rescue_a_choice(first):
    body = "[[view:lru_cache]]\n" + BODY
    _check(f"[[view:{first}]]\n{body}", body, "tree" if first == "tree" else None)


def test_no_tentative_selection_and_no_second_binding_after_finish():
    parser = PresentationParser(CHOICES)
    for chunk in ("[", "[view:", "", "tree", "]]", "\r"):
        assert parser.feed(chunk) == ""
        assert parser.choice is None
    assert parser.feed("\n首") == "首"
    assert parser.choice == "tree"
    assert parser.feed("段") == "段"
    assert parser.finish() == ""
    assert parser.feed("[[view:lru_cache]]\n") == "[[view:lru_cache]]\n"
    assert parser.choice == "tree"


def test_ordinary_prefix_mismatch_is_emitted_before_newline():
    parser = PresentationParser(CHOICES)
    assert parser.feed("[[v") == ""
    assert parser.feed("alue") == "[[value"
    assert parser.feed("]]") == "]]"
    assert parser.finish() == ""


def test_overflow_is_literal_and_does_not_wait_for_newline():
    parser = PresentationParser(CHOICES)
    prefix = "[[view:" + "a" * 57
    assert "".join(parser.feed(c) for c in prefix) == prefix
    tail = "a" * 100_000 + "]]\n[[view:tree]]\n"
    assert parser.feed(tail) is tail
    assert parser.finish() == ""
    assert parser.choice is None
    assert split_presentation(prefix + tail, CHOICES) == (prefix + tail, None)


def test_exact_buffer_boundary_is_independent_of_chunking():
    header = "[[view:" + "a" * 53 + "]]"
    _check(header + "\r\n" + BODY, BODY, None)
    overlong = "[[view:" + "a" * 54 + "]]\r\n" + BODY
    _check(overlong, overlong, None)


def test_reserved_none_and_overlong_identifier_cannot_be_enabled_by_choices():
    for kind in ("none", "a" * 25):
        _check(f"[[view:{kind}]]\n{BODY}", BODY, None, (kind,))
