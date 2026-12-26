"""Development-only synthetic evidence paths."""

from copy import deepcopy

import pytest

from scripts.ctx44_diagnosis import classify


def case():
    ids = ["a", "b", "c", "noise"]
    return dict(
        stages={k: ids.copy() for k in ("authorized", "retrieved", "selected", "delivered")},
        routes=[["left", "right"], ["both"]],
        available={"a": ["left"], "b": ["right"], "c": ["both"], "noise": []},
        action="answer",
        refs=["a", "b"],
    )


@pytest.mark.parametrize("action", ["answer", "deny", "write", "check"])
@pytest.mark.parametrize(
    "refs,label",
    [
        (["a", "b"], "supported"),
        (["c"], "supported"),
        (["a", "c"], "redundant_citation"),
        (["a", "b", "noise"], "redundant_citation"),
        (["a"], "incomplete_citation"),
        ([], "incomplete_citation"),
        (["a", "x"], "unseen_citation"),
    ],
)
def test_claim_structure(action, refs, label):
    data = case()
    data.update(action=action, refs=refs)
    before = deepcopy(data)
    assert classify(**data) == label
    assert data == before


@pytest.mark.parametrize(
    "index,label",
    enumerate(["unsupported_input", "lost_retrieval", "lost_selection", "lost_assembly"]),
)
def test_first_loss_and_visible_abstention(index, label):
    data = case()
    for name in list(data["stages"])[index:]:
        data["stages"][name] = ["a"]
    if index == 0:
        data["available"] = {"a": ["left"]}
    data["refs"] = ["a"]
    assert classify(**data) == label
    data.update(action="unknown", refs=[])
    assert classify(**data) == "correct_abstention"
    data["refs"] = ["b"]
    assert classify(**data) == "unseen_citation"


def test_alternative_survives():
    data = case()
    data["stages"]["retrieved"] = ["c", "noise"]
    data["stages"]["selected"] = data["stages"]["delivered"] = ["c"]
    data["refs"] = ["c"]
    assert classify(**data) == "supported"
    data["action"] = "unknown"
    assert classify(**data) == "over_abstention"


@pytest.mark.parametrize(
    "changes",
    [
        dict(parsed=False),
        dict(parsed=1),
        dict(action="refuse"),
        dict(action=[]),
        dict(refs="a"),
        dict(refs=["a", "a"]),
        dict(refs=[" "]),
        dict(refs=[[]]),
        dict(stages=None),
        dict(stages={}),
        dict(available=None),
        dict(available={}),
        dict(available={**case()["available"], "extra": []}),
        dict(routes=[]),
        dict(routes=[[]]),
        dict(routes=[None]),
    ],
)
def test_invalid_before_classification(changes):
    assert classify(**(case() | changes)) == "invalid"


@pytest.mark.parametrize("bad", [["a", "a"], ["x"], [1], None, "a", ("a",)])
def test_invalid_stage(bad):
    data = case()
    data["stages"]["delivered"] = bad
    assert classify(**data) == "invalid"


def test_order_and_reintroduction():
    data = case()
    assert classify(**(data | dict(stages=dict(reversed(data["stages"].items()))))) == "invalid"
    data["stages"]["retrieved"] = []
    assert classify(**data) == "invalid"


def test_empty_input():
    data = case()
    data.update(stages=dict.fromkeys(data["stages"], []), available={}, refs=[])
    assert classify(**data) == "unsupported_input"
    data["action"] = "unknown"
    assert classify(**data) == "correct_abstention"


def test_invalid_hidden_slot_precedes_unseen_citation():
    data = case()
    data["stages"]["delivered"] = []
    data["available"]["noise"] = ["bad", "bad"]
    assert classify(**data) == "invalid"


def test_reordered_sources_are_valid():
    data = case()
    data["stages"]["selected"].reverse()
    assert classify(**data) == "supported"
