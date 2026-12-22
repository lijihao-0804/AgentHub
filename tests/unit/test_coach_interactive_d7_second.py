"""Second-stage regression: compact view size and raw control-line limits."""

import json

import pytest

from packages.agent_runtime.interactive import resolve_interactive
from packages.agent_runtime.presentation import PresentationParser, split_presentation
from packages.core.interactive import normalize_view

_UI = ("interactive_v1",)
_BODY = "四张表使用相同的列。"


def _tables(cell):
    return {
        "v": 1,
        "blocks": [
            {
                "type": "table",
                "title": "标题",
                "columns": list("甲乙丙丁戊"),
                "rows": [[cell] * 5 for _ in range(8)],
            }
            for _ in range(4)
        ],
    }


@pytest.fixture(params=["literal", "quotes", "escaped_unicode"])
def encoded(request):
    # No padding or whitespace. The two Chinese encodings decode to identical data.
    view = _tables(('"' if request.param == "quotes" else "中") * 64)
    raw = json.dumps(view, ensure_ascii=request.param == "escaped_unicode", separators=(",", ":"))
    assert json.loads(raw) == view
    return view, raw


def test_full_tables_do_not_leak_into_text_even_on_overflow(encoded):
    _, raw = encoded
    line = f"[[ui:{raw}]]\n"
    parser = PresentationParser(_UI)
    for start in range(0, len(line), 37):
        assert parser.feed(line[start : start + 37]) == ""
    assert parser.feed(_BODY) + parser.finish() == _BODY
    assert split_presentation(line + _BODY, _UI) == (_BODY, parser.choice)


def _compact(view):
    return json.dumps(view, ensure_ascii=False, separators=(",", ":"))


def test_full_tables_normalize_by_compact_size(encoded):
    view, raw = encoded
    # Escaped Chinese shrinks on re-encoding. Literal quotes still require escaping.
    expected = view if len(_compact(view)) <= 12_280 else None
    assert normalize_view(json.loads(raw)) == expected


def test_full_tables_obey_wire_limit_before_normalization(encoded):
    view, raw = encoded
    line = f"[[ui:{raw}]]\n"
    body, choice = split_presentation(line + _BODY, _UI)
    assert body == _BODY
    if len(line) > 12_288:
        assert choice is None
        assert resolve_interactive(raw, None) is None
    else:
        assert choice == raw
        assert resolve_interactive(choice, None) == view


@pytest.mark.parametrize("size", [12_279, 12_280, 12_281])
def test_compact_view_limit_in_unicode_code_points(size):
    view = _tables("中" * 64)
    # Each substitution adds one JSON escape without growing the decoded cell.
    extra = size - len(_compact(view))
    for block in view["blocks"]:
        for row in block["rows"]:
            for i in range(len(row)):
                count = min(extra, 64)
                row[i] = '"' * count + "中" * (64 - count)
                extra -= count
    raw = _compact(view)
    assert len(raw) == size < len(raw.encode("utf-8"))
    expected = view if size <= 12_280 else None
    assert normalize_view(view) == expected
    assert resolve_interactive(raw, None) == expected
