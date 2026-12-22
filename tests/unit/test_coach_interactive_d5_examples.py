"""Frame boundaries and public selection contract for IF coach-arrays.js."""

import pytest

from packages.core.interactive_examples import example_state
from packages.core.presentation import PROBLEM_BY_KIND


def example(kind, **fields):
    return {"type": "example", "kind": kind, **fields}


@pytest.mark.parametrize("kind", PROBLEM_BY_KIND)
def test_preset_does_not_guess_a_local_frame(kind):
    block = example(kind)
    topic = example_state(block, 0, None)
    assert set(topic) == {"title", "algorithm", "position"}
    assert topic["title"] and topic["algorithm"] and "无精确" in topic["position"]
    assert example_state(block, 1, None) is None


def test_move_reads_before_swapping_and_keeps_original_input_detached():
    block = example("array", input=[0, -999, 0, 999])
    expected = [
        (0, [0, -999, 0, 999]),
        (0, [0, -999, 0, 999]),
        (1, [-999, 0, 0, 999]),
        (1, [-999, 0, 0, 999]),
    ]
    for frame, (write, cells) in enumerate(expected):
        state = example_state(block, frame, None)
        assert (state["W"], state["R"], state["cells"]) == (write, frame, cells)
        assert state["input"] == [0, -999, 0, 999]
        state["input"].clear()
        state["cells"].clear()
    assert example_state(block, 4, None)["result"] == [-999, 999, 0, 0]
    assert example_state(block, 5, None) is None
    assert block["input"] == [0, -999, 0, 999]


@pytest.mark.parametrize(
    ("data", "target", "pointers", "result"),
    [
        ([], -999, [], -1),
        ([1, 3, 3, 3, 7], 3, [(0, 2, 4)], 2),
        ([1, 3, 7, 9], 4, [(0, 1, 3), (2, 2, 3)], -1),
        ([1, 2, 3, 4], 4, [(0, 1, 3), (2, 2, 3), (3, 3, 3)], 3),
    ],
)
def test_binary_closed_interval_and_extra_return_frame(data, target, pointers, result):
    block = example("binary_search", input=[999], target=999)
    sample = example("binary_search", input=data, target=target)
    for frame, expected in enumerate(pointers):
        state = example_state(block, frame, sample)
        assert (state["L"], state["M"], state["R"]) == expected
        assert state["value"] == data[expected[1]]
        assert "result" not in state
    end = example_state(block, len(pointers), sample)
    assert (end["input"], end["target"], end["result"]) == (data, target, result)
    assert example_state(block, len(pointers) + 1, sample) is None


def test_window_keeps_candidate_outside_and_first_longest_on_ties():
    block = example("sliding_window")
    sample = example("sliding_window", input="甲bb甲")
    current = example_state(block, 2, sample)
    assert (current["L"], current["R"], current["window"]) == (0, 2, "甲b")
    assert current["repeated"] and current["previous"] == 1
    current = example_state(block, 3, sample)
    assert current["L"] == 2 and current["previous"] == 0 and not current["repeated"]
    end = example_state(block, 4, sample)
    assert (end["result"], end["start"], end["substring"]) == (2, 0, "甲b")
    assert example_state(block, 5, sample) is None
    assert example_state(block, 0, example("sliding_window", input=""))["result"] == 0


@pytest.mark.parametrize("frame", [-1, 0.0, True, "0", None, 4095, 4096])
def test_strict_frame(frame):
    assert example_state(example("array", input=[1]), frame, None) is None


@pytest.mark.parametrize(
    "bad",
    [
        example("array", input=[]),
        example("array", input=[True]),
        example("array", input=[1000]),
        example("array", input=[0] * 13),
        example("array", input=[0], target=1),
        example("binary_search", input=[2, 1], target=1),
        example("binary_search", input=[2]),
        example("sliding_window", input="a b"),
        example("dp", input=[1]),
        {"type": "animation", "problem_id": 283},
    ],
)
def test_invalid_source_or_replacement_cannot_bypass_validation(bad):
    kind = bad.get("kind", "array")
    assert example_state(example(kind), 0, bad) is None
    assert example_state(bad, 0, example("array", input=[1])) is None


def test_replacement_requires_matching_kind_and_complete_data():
    source = example("array", input=[1])
    assert example_state(source, 0, example("binary_search", input=[1], target=1)) is None
    assert example_state(source, 0, example("array")) is None
    assert example_state(example("dp"), 0, example("dp")) is None
