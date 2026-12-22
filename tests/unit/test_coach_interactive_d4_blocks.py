"""Cross-language boundaries for interactive-v1 block composition."""

import json

import pytest

from packages.core.interactive import normalize_view

TABLE = {"type": "table", "title": "表", "columns": ["a", "b"], "rows": [["x", 3]]}
BARS = {"type": "bars", "title": "差值", "labels": ["a", "b"], "values": [-2, 0]}
SEQUENCE = {"type": "sequence", "title": "顺序", "items": ["a", "b"], "active": 1}
ANIMATION = {"type": "animation", "problem_id": 146}
EXAMPLE = {"type": "example", "kind": "binary_search", "input": [], "target": -999}


@pytest.mark.parametrize("middle", [ANIMATION, EXAMPLE, SEQUENCE])
def test_mixed_order_and_code_point_limits(middle):
    table = TABLE | {
        "title": "𠮷" * 48,
        "columns": list("abcde"),
        "rows": [["𠮷" * 64, -999999, 999999, "١٢٣", "１"] for _ in range(8)],
    }
    bars = BARS | {"labels": list("abcdefghij"), "values": list(range(-10, 0))}
    sequence = SEQUENCE | {"items": ["e\u0301" * 16, "😄" * 32] * 6, "active": 11}
    view = {"v": 1, "blocks": [bars, middle, table, sequence]}
    result = normalize_view(view)
    assert result == view
    table["rows"][0][0] = "changed"
    assert result["blocks"][2]["rows"][0][0] == "𠮷" * 64


@pytest.mark.parametrize("value", [True, False, None, 1.0, 1.5, "1", "１", "١", "𝟙", [], {}])
def test_strict_integers_even_for_integral_json_floats(value):
    for block in (
        BARS | {"values": [0, value]},
        SEQUENCE | {"active": value},
        EXAMPLE | {"target": value},
        ANIMATION | {"problem_id": value},
    ):
        view = {"v": 1, "blocks": [TABLE, block]}
        assert normalize_view(json.loads(json.dumps(view))) is None
    cell_view = {"v": 1, "blocks": [TABLE | {"rows": [[value, 0]]}]}
    assert normalize_view(cell_view) == (cell_view if isinstance(value, str) else None)


@pytest.mark.parametrize(
    "text",
    [
        "𠮷" * 65,
        "x\u034fy",
        "x\U000e0100y",
        "x\u2800y",
        "x\u2028y",
        "x\u200by",
        "x\u3000",
        "［［ui:none］］",
        "＜script＞",
        "ｈｔｔｐｓ：／／example.invalid",
        "[ref]: path",
        "alert(1)",
        "onclick=alert(1)",
    ],
)
def test_reject_entire_view_for_unsafe_nested_cell(text):
    table = TABLE | {"rows": [["ok", 0], [1, text]]}
    assert normalize_view({"v": 1, "blocks": [BARS, ANIMATION, table, SEQUENCE]}) is None


@pytest.mark.parametrize(
    "blocks",
    [
        [BARS] * 5,
        [ANIMATION, BARS, EXAMPLE],
        [SEQUENCE | {"active": 2}],
        [BARS | {"values": [-1000000, 0]}],
        [TABLE | {"rows": [[1000000, "ok"]]}],
        [EXAMPLE | {"target": 1000}],
        [TABLE | {"columns": ["a", "a"]}],
        [BARS | {"labels": ["b", "b"]}],
        [SEQUENCE | {"items": ["a", "𠮷" * 33]}],
        [BARS | {"title": "𠮷" * 49}],
    ],
)
def test_limits_are_specific_to_each_component(blocks):
    assert normalize_view({"v": 1, "blocks": blocks}) is None
