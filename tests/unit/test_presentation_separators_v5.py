"""Offline, synthetic control framing. No gateway, stored answers or private inputs."""

import pytest

from packages.agent_runtime.presentation import (
    CoachOutputParser,
    PresentationParser,
    split_presentation,
)

UI = ("interactive_v1",)
RAW = '{"v":1,"blocks":[{"type":"sequence","title":"PRIVATE","items":["甲","乙"],"active":0}]}'
HEAD = "[[ui:" + RAW + "]]"
NONE = "[[ui:none]]"
BODY = "先检查边界。🌿" + r"\n保留正文转义" + "\r\n  下一行。"


def _check(wire, body, choice=None, *, diagnostic=None):
    assert split_presentation(wire, UI) == (body, choice)

    def check(chunks):
        for cls in (PresentationParser, CoachOutputParser):
            parser = cls(UI)
            actual = ""
            for chunk in chunks:
                actual += parser.feed(chunk)
                assert body.startswith(actual)
            actual += parser.finish()
            assert actual == body
            if isinstance(parser, CoachOutputParser):
                assert parser.choice == (choice if body.strip() else None)
                assert parser.control_diagnostic == diagnostic
                assert parser.empty_reason == "CONTROL_NO_BODY"
            else:
                assert parser.choice == choice

    check(wire)
    if len(wire) < 500:
        for cut in range(len(wire) + 1):
            check((wire[:cut], "", wire[cut:]))
    else:
        check((wire[:12_287], wire[12_287:12_288], wire[12_288:]))


@pytest.mark.parametrize("head", [HEAD, NONE])
@pytest.mark.parametrize("indent", ["\u3000", "\u00a0", " \t\u2009\u3000"])
def test_indent_preserved_without_granting_a_view(head, indent):
    _check(head + indent + BODY, indent + BODY)


@pytest.mark.parametrize("short", ["0", "yes", "👩‍💻"])
def test_none_preserves_indented_short_answers(short):
    _check(NONE + "\u3000" + short, "\u3000" + short)


@pytest.mark.parametrize(("escaped", "blank"), [(r"\n", "\n"), (r"\r\n", "\r\n")])
def test_escaped_blank_line_keeps_one_blank_line_and_does_not_unescape_body(escaped, blank):
    _check(HEAD + escaped * 2 + BODY, blank + BODY)
    _check(HEAD + escaped * 2 + '"PRIVATE"', "", diagnostic="ambiguous")


@pytest.mark.parametrize("head", [HEAD, NONE])
@pytest.mark.parametrize("separator", [r"\n", r"\r\n", "\r", "\u2028", "\u2029"])
def test_only_the_first_break_is_consumed(head, separator):
    body = "\u3000**重点**\n" + BODY
    _check(head + separator + body, body)


def test_cr_waits_for_lf_or_independent_prose():
    parser = CoachOutputParser(UI)
    assert parser.feed(HEAD + "\r") == ""
    assert parser.choice is None
    assert parser.feed("HTTP ") == ""
    assert parser.feed("uses") == "HTTP uses"
    assert parser.finish() == ""
    assert parser.choice is None
    for ending in ("\n", "\r\n"):
        _check(HEAD + ending + BODY, BODY, RAW)
        _check(HEAD + " " + ending + BODY, BODY)


def test_noncanonical_header_cannot_authorize_another_negotiated_format():
    for choices in (("tree",), UI):
        parser = CoachOutputParser(choices)
        assert parser.feed(HEAD + r"\n" + BODY) + parser.finish() == BODY
        assert parser.choice is None
    wire = "[[view:tree]]\r" + BODY
    assert split_presentation(wire, ("tree",)) == (wire, None)


@pytest.mark.parametrize("separator", ["\u3000", r"\n", "\r"])
def test_new_boundaries_never_repair_missing_or_invalid_headers(separator):
    for header in (
        HEAD[:-1],
        HEAD[:-2],
        HEAD[:-3],
        HEAD.replace("PRIVATE", "PRIVATE]]" + separator + "隐藏片段"),
        HEAD.replace('"v":1', '"v":1,"v":1'),
        HEAD.replace('"active":0', '"active":false'),
        HEAD.replace("ui:", "ＵＩ："),
        '[[ui:{"payload":"PRIVATE"}]]',
        '[[ui:{"payload":"PRIVATE]]',
    ):
        text = header + separator + "不可见"
        for chunks in (text, [text]):
            parser = CoachOutputParser(UI)
            assert "".join(parser.feed(c) for c in chunks) + parser.finish() == ""
            assert parser.choice is None
            assert parser.control_diagnostic in ("incomplete", "other")


@pytest.mark.parametrize("separator", ["\u3000", r"\n", "\r"])
def test_ambiguous_continuations_do_not_become_answers(separator):
    for fragment in ("PRIVATE", "1.25", '"key":"PRIVATE"', "]]", "{", "##", "1."):
        _check(HEAD + separator + fragment, "", diagnostic="ambiguous")
    _check(HEAD + separator + HEAD + "\n" + BODY, BODY)
    visible = separator + BODY if separator == "\u3000" else BODY
    _check(HEAD + separator + BODY + "[[ui:" + RAW, visible)
    _check(HEAD + separator + BODY + HEAD + "\n尾段", visible + "尾段")


@pytest.mark.parametrize("tail", [r"\\n", r"\t", r"\u000a", "\x00", "\u200b", "\ufeff"])
def test_no_recursive_decoding_or_generic_control_stripping(tail):
    _check(HEAD + tail + "隐藏片段", "", diagnostic="ambiguous")


@pytest.mark.parametrize("ending", ["\r", r"\n", r"\r\n", "\n", "\r\n"])
def test_raw_limit_includes_separator(ending):
    for extra in (0, 1):
        pad = 12_288 - len(HEAD + ending) + extra
        raw = RAW.replace("{", "{" + " " * pad, 1)
        marker = "[[ui:" + raw + "]]" + ending
        canonical = ending.endswith("\n")
        body = BODY if canonical or not extra else BODY.partition("\n")[2]
        _check(marker + BODY, body, raw if canonical and not extra else None)
        if extra and not canonical:
            _check(marker + "首行", "", diagnostic="other")


@pytest.mark.parametrize(
    ("wire", "diagnostic"),
    [
        (HEAD, "no_body"),
        (HEAD + "\r\n\u200b", "no_body"),
        (NONE, "no_body"),
        (NONE + "\n", "no_body"),
        (HEAD + r"\n", "no_body"),
        (HEAD[:-1], "incomplete"),
        ('[[ui:{"key":"PRIVATE', "incomplete"),
        (HEAD + "PRIVATE", "ambiguous"),
        (HEAD + "\\", "ambiguous"),
        ("[[ui:bad]]\n", "other"),
        ("[[ui:{}]]", "other"),
        ("[[view:none]]", "other"),
        (HEAD + "\n[[view:none]]\n", "other"),
    ],
)
def test_diagnostic_is_bounded_and_read_only(wire, diagnostic):
    for chunks in (wire, [wire]):
        parser = CoachOutputParser(UI)
        assert "".join(parser.feed(c) for c in chunks) + parser.finish() == ""
        assert parser.empty_reason == "CONTROL_NO_BODY"
        assert parser.control_diagnostic == diagnostic
        with pytest.raises(AttributeError):
            parser.control_diagnostic = "PRIVATE"


def test_no_diagnostic_without_a_control_or_with_an_answer():
    for wire in ("", "\u200b", BODY, HEAD + "\n" + BODY):
        parser = CoachOutputParser(UI)
        parser.feed(wire)
        parser.finish()
        assert parser.control_diagnostic is None
        if wire != HEAD + "\n" + BODY:
            assert parser.empty_reason == "NO_VISIBLE_TEXT"
