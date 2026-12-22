"""Interactive-v1 validation at the shared contract boundary."""

import pytest

from packages.core import animation_catalog
from packages.core.interactive import normalize_view, valid_label
from packages.core.presentation import PROBLEM_BY_KIND


def view(block):
    return {"v": 1, "blocks": [block]}


def example(kind, **params):
    return {"type": "example", "kind": kind, **params}


def test_animation_membership():
    animations = animation_catalog.ANIMATIONS
    assert animations
    for problem in animations:
        value = view({"type": "animation", "problem_id": problem})
        assert normalize_view(value) == value
    for unknown in (max(animations) + 1, 0, -1, True, 1.0, "1", [], None):
        assert normalize_view(view({"type": "animation", "problem_id": unknown})) is None
    extra = {"type": "animation", "problem_id": next(iter(animations)), "steps": []}
    assert normalize_view(view(extra)) is None


@pytest.mark.parametrize("kind", PROBLEM_BY_KIND)
def test_presets(kind):
    value = view(example(kind))
    assert normalize_view(value) == value
    assert normalize_view(view(example(kind, input=None))) is None
    assert normalize_view(view(example(kind, steps=[]))) is None
    if kind not in ("array", "binary_search", "sliding_window"):
        assert normalize_view(view(example(kind, input=[1]))) is None


@pytest.mark.parametrize(
    "block",
    [
        example("array", input=[999, 0, -999] * 4),
        example("array", input=[0]),
        example("binary_search", input=[], target=-999),
        example("binary_search", input=[-999, 0, 0, 999], target=999),
        example("sliding_window", input=""),
        example("sliding_window", input="一龿A0" * 3),
    ],
)
def test_custom_input_is_detached(block):
    value = view(block)
    result = normalize_view(value)
    assert result == value and result is not value
    assert result["blocks"] is not value["blocks"]
    clean = result["blocks"][0]
    assert clean is not block
    if type(block["input"]) is list:
        clean["input"].append(42)
        assert 42 not in block["input"]
    assert normalize_view(normalize_view(value)) == value


@pytest.mark.parametrize("bad", [True, False, 0.0, "0", None, -1000, 1000, 10**100, [], {}])
def test_strict_integers(bad):
    for block in (
        example("array", input=[bad]),
        example("binary_search", input=[bad], target=0),
        example("binary_search", input=[0], target=bad),
    ):
        assert normalize_view(view(block)) is None


@pytest.mark.parametrize(
    "block",
    [
        None,
        [],
        {},
        {"type": "animation"},
        {"type": "example"},
        {"type": "html", "kind": "array"},
        example([]),
        example("unknown"),
        example("array", input=[]),
        example("array", input=(1,)),
        example("array", input=[0] * 13),
        example("array", input=[1], target=1),
        example("binary_search", input=[0]),
        example("binary_search", target=0),
        example("binary_search", input=[1, 0], target=0),
        example("binary_search", input=[0] * 13, target=0),
        example("binary_search", input=[0], target=0, step=1),
        example("sliding_window", input=[]),
        example("sliding_window", input="a", target=1),
        *(
            example("sliding_window", input=s)
            for s in ("a" * 13, " ", "a\n", "Ａ", "١", "㐀", "🔥")
        ),
    ],
)
def test_invalid_block(block):
    assert normalize_view(view(block)) is None


def test_exact_envelope():
    block = example("tree")
    for bad in (None, [], {}, {"blocks": [block]}, {"v": 1}, {**view(block), "extra": 1}):
        assert normalize_view(bad) is None
    for version in (True, 1.0, "1", 0, 2, None):
        assert normalize_view({"v": version, "blocks": [block]}) is None
    for blocks in ([], [block, block], [block, {}], (block,), block, None):
        assert normalize_view({"v": 1, "blocks": blocks}) is None


TABLE = {"type": "table", "title": "变化：计数", "columns": ["位置", "值"], "rows": [["起点", 3]]}
BARS = {"type": "bars", "title": "差值", "labels": ["甲", "乙"], "values": [-2, 0]}
SEQUENCE = {"type": "sequence", "title": "遍历", "items": ["a", "a"], "active": 1}
ANIMATION = {"type": "animation", "problem_id": next(iter(animation_catalog.ANIMATIONS))}


@pytest.mark.parametrize("player", [ANIMATION, example("array", input=[0, 1]), BARS])
def test_ordered_composition_and_detached_data(player):
    blocks = [TABLE, player, SEQUENCE, BARS]
    value = {"v": 1, "blocks": blocks}
    clean = normalize_view(value)
    assert clean == value and normalize_view(clean) == value
    for src, out in zip(blocks, clean["blocks"], strict=True):
        assert src is not out
        for key, item in src.items():
            if isinstance(item, list):
                assert item is not out[key]
    assert clean["blocks"][0]["rows"][0] is not TABLE["rows"][0]
    assert normalize_view({"v": 1, "blocks": blocks + [TABLE]}) is None


@pytest.mark.parametrize("first", [ANIMATION, example("tree")])
@pytest.mark.parametrize("last", [ANIMATION, example("dp")])
def test_one_player_across_all_positions(first, last):
    assert normalize_view({"v": 1, "blocks": [first, TABLE, last]}) is None


@pytest.mark.parametrize(
    "block",
    [
        {**TABLE, "columns": ["a"], "rows": [[0]]},
        {**TABLE, "columns": list("abcde"), "rows": [["𠮷" * 64, -999999, 999999, 0, "Ｑ"]] * 8},
        {**BARS, "values": [-999999, -1]},
        {**BARS, "values": [0, 0]},
        {**BARS, "labels": ["一"], "values": [999999]},
        {**BARS, "labels": list("0123456789"), "values": list(range(10))},
        {**SEQUENCE, "items": ["𠮷" * 32] * 12, "active": 11},
        {**SEQUENCE, "items": ["起点"], "active": 0},
    ],
)
def test_data_limits_and_required_fields(block):
    value = view({**block, "title": "𠮷" * 48})
    assert normalize_view(value) == value
    for key in block:
        assert normalize_view(view({k: v for k, v in block.items() if k != key})) is None
    assert normalize_view(view({**block, "title": "𠮷" * 49})) is None
    assert normalize_view(view({**block, "unknown": None})) is None


@pytest.mark.parametrize(
    "bad",
    [
        {**TABLE, "columns": []},
        {**TABLE, "columns": ["x", "x"]},
        {**TABLE, "columns": list("abcdef"), "rows": [[0] * 6]},
        {**TABLE, "columns": ["x" * 33, "y"]},
        {**TABLE, "rows": []},
        {**TABLE, "rows": [[0, 1]] * 9},
        {**TABLE, "rows": [[0, 1], [2]]},
        {**TABLE, "rows": [(0, 1)]},
        {**TABLE, "rows": [["a" * 65, 0]]},
        {**BARS, "labels": [], "values": []},
        {**BARS, "labels": ["x", "x"]},
        {**BARS, "labels": list("abcdefghijk"), "values": [0] * 11},
        {**BARS, "labels": ["x", []]},
        {**BARS, "values": [1]},
        {**BARS, "values": ["1", 2]},
        {**SEQUENCE, "items": []},
        {**SEQUENCE, "items": ["a"] * 13},
        {**SEQUENCE, "items": [1, 2]},
        {**SEQUENCE, "items": ["a", "𠮷" * 33]},
        *({**SEQUENCE, "active": n} for n in (-1, 2, True, 1.0, "1")),
    ],
)
def test_invalid_data_drops_entire_composition(bad):
    assert normalize_view({"v": 1, "blocks": [TABLE, bad, ANIMATION]}) is None


@pytest.mark.parametrize("bad", [True, False, 1.0, 1000000, -1000000, None, {}, []])
def test_data_integers(bad):
    assert normalize_view(view({**BARS, "values": [bad, 0]})) is None
    assert normalize_view(view({**TABLE, "rows": [[bad, 0]]})) is None


@pytest.mark.parametrize(
    "s",
    [
        "",
        " x",
        "x　",
        "\n",
        "a\rb",
        "a\tb",
        "a\u2028b",
        "a\u2029b",
        "x\u0000",
        "\u200b",
        "x\u202ey",
        "a\ud800",
        "\ue000",
        "\u0378",
        "\u034f",
        "\u3164",
        "\ufe0f",
        "\U000e0100",
        "a\u2800b",
        "a\ufeffb",
        "<b>",
        "＜b＞",
        "a>",
        "\x60x\x60",
        "[[ui:none]]",
        "］］",
        "httPs://x",
        "www.x",
        "例子 example.org/a",
        "ＥＸＡＭＰＬＥ．ＯＲＧ",
        "127.0.0.1",
        "//x",
        "custom:abc",
        "javascript:alert(1)",
        "onload=run()",
        "alert(1)",
        "data:text/plain,x",
        "[x](relative)",
        "[x][ref]",
        "[x]: /path",
        "![a](b)",
        "［x］（y）",
    ],
)
def test_invalid_display_text_in_all_slots(s):
    assert not valid_label(s, 64)
    for block in (
        {**TABLE, "title": s},
        {**TABLE, "columns": [s, "y"]},
        {**TABLE, "rows": [[s, 1]]},
        {**BARS, "labels": [s, "y"]},
        {**SEQUENCE, "items": ["x", s]},
    ):
        assert normalize_view(view(block)) is None


def test_plain_text_preserves_code_points():
    for s in ("LRU：容量变化", "区间：[0, 2)", "dp[i][j]", "a[0]", "Ｑ", "e\u0301", "甲　乙", "𠮷"):
        assert valid_label(s, len(s))
        assert not valid_label(s, len(s) - 1)
        value = view({**SEQUENCE, "title": s})
        assert normalize_view(value) == value
