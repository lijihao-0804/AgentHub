"""Interactive-v1 validation at the shared contract boundary."""

import pytest

from packages.core import animation_catalog
from packages.core.interactive import normalize_view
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
