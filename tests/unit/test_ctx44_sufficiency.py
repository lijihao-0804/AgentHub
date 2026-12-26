from itertools import combinations

import pytest

from scripts.ctx44_sufficiency import assess


def test_visible_and_cited_coverage_are_independent():
    routes = [["origin", "time", "scope"], ["receipt"]]
    evidence = {"a": ["time"], "b": ["receipt"], "attachment": ["extra"]}
    assert assess(routes, evidence, ["a"]) == {
        "complete": True,
        "supported": False,
        "minimal": False,
        "missing": [["origin", "scope"], []],
    }
    assert assess(routes, evidence, ["b"])["minimal"]
    assert not assess(routes, evidence, ["b", "attachment"])["minimal"]
    assert assess(routes, evidence) == assess(routes, evidence, list(evidence))


def test_empty_evidence_and_empty_selection():
    assert assess([["x"]], {}) == {
        "complete": False,
        "supported": False,
        "minimal": False,
        "missing": [["x"]],
    }
    evidence = {"a": ["x"], "b": []}
    assert not assess([["x"]], evidence, [])["supported"]
    assert not assess([["x"]], evidence)["minimal"]
    assert assess([["x"]], {"a": ["x"]})["minimal"]


def test_minimality_matches_single_removal_oracle():
    routes = [["x", "y"], ["z"], ["x", "w"]]
    evidence = {"a": ["x"], "b": ["y", "w"], "c": ["z"], "d": ["x", "y"], "e": []}

    def covers(ids):
        union = {slot for event in ids for slot in evidence[event]}
        return any(set(route) <= union for route in routes)

    for size in range(len(evidence) + 1):
        for ids in combinations(evidence, size):
            result = assess(routes, evidence, list(ids))
            assert result["supported"] == covers(ids)
            assert result["minimal"] == (
                covers(ids) and all(not covers(set(ids) - {event}) for event in ids)
            )


@pytest.mark.parametrize(
    "routes",
    [
        None,
        (),
        [],
        [[]],
        ["x"],
        [["x", "x"]],
        [["x", "y"], ["y", "x"]],
        [[""]],
        [[" "]],
        [[" x"]],
        [["x\n"]],
        [[True]],
        [[[]]],
        [["x" * 257]],
        [[str(i)] for i in range(1025)],
    ],
)
def test_invalid_routes(routes):
    with pytest.raises(ValueError):
        assess(routes, {})


@pytest.mark.parametrize(
    "available",
    [
        None,
        [],
        {1: []},
        {"": []},
        {"a": "x"},
        {"a": ["x", "x"]},
        {"a": [None]},
        {"a": [""]},
        {"a": [0] * 131072},
    ],
)
def test_invalid_even_when_uncited(available):
    with pytest.raises(ValueError):
        assess([["x"]], available, [])


@pytest.mark.parametrize("cited", ["a", ("a",), ["missing"], ["a", "a"], [[]], [False]])
def test_invalid_citations(cited):
    with pytest.raises(ValueError):
        assess([["x"]], {"a": ["x"], "b": []}, cited)


def test_large_route_with_unique_suppliers():
    row = [str(i) for i in range(10000)]
    assert assess([row], {key: [key] for key in row})["minimal"]
