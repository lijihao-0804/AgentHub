"""Independent public schema checks with synthetic data only."""

from itertools import permutations, product

import pytest

from packages.core.interactive import normalize_view
from packages.core.interactive_graph import graph_steps


def _view(*blocks):
    return {"v": 1, "blocks": list(blocks)}


def _graph(nodes):
    return {"type": "graph", "title": "路径", "nodes": nodes, "edges": [[0, 1, 0]], "start": 0}


@pytest.mark.parametrize("names", [["é", "e\u0301"], ["가", "\u1100\u1161"]])
@pytest.mark.parametrize("kind", ["graph", "bars", "table"])
def test_canonically_equivalent_keys_are_ambiguous(names, kind):
    block = {
        "graph": _graph(names),
        "bars": {"type": "bars", "title": "成绩", "labels": names, "values": [-1, 0]},
        "table": {"type": "table", "title": "成绩", "columns": names, "rows": [[0, 1]]},
    }[kind]
    sequence = {"type": "sequence", "title": "步骤", "items": ["开始"], "active": 0}
    assert normalize_view(_view(sequence, block)) is None


def test_distinct_names_and_repeated_values_keep_original_spelling():
    view = _view(
        _graph(["e\u0301", "E", "①", "1", "بيت", "橋", "駅", "क"]),
        {"type": "sequence", "title": "順番", "items": ["é", "e\u0301"], "active": 0},
        {"type": "table", "title": "温度", "columns": ["零", "文本"], "rows": [[0, "0"]]},
        {"type": "bars", "title": "值", "labels": ["a", "A"], "values": [-999999, 999999]},
    )
    assert normalize_view(view) == view


@pytest.mark.parametrize("bad", [None, False, True, 0.0, "0", "", [], {}, -1, 1000])
def test_edge_weight_never_coerced_or_defaulted(bad):
    graph = _graph(["始", "终"])
    graph["edges"][0][2] = bad
    assert normalize_view(_view(graph)) is None
    graph["edges"][0].pop()
    assert normalize_view(_view(graph)) is None


def test_missing_data_is_not_a_zero_or_an_empty_trace():
    frame = {"caption": "初始", "cells": [0], "active": 0}
    trace = {"type": "trace", "title": "推演", "frames": [frame, frame.copy()]}
    bars = {"type": "bars", "title": "数量", "labels": ["甲"], "values": [0]}
    assert normalize_view(_view(bars, trace))
    for field in frame:
        for value in (None, [], False):
            trace["frames"][1] = {**frame, field: value}
            assert normalize_view(_view(bars, trace)) is None
        trace["frames"][1] = {k: v for k, v in frame.items() if k != field}
        assert normalize_view(_view(bars, trace)) is None


def test_every_three_node_zero_or_unit_graph_against_simple_paths():
    arcs = list(permutations(range(3), 2))
    for weights in product((None, 0, 1), repeat=len(arcs)):
        costs = {arc: w for arc, w in zip(arcs, weights, strict=True) if w is not None}
        if not costs:
            continue
        graph = _graph(["源", "β", "駅"])
        graph["edges"] = [[a, b, w] for (a, b), w in costs.items()]
        for source in range(3):
            graph["start"] = source
            steps = graph_steps(graph)
            expected = [None] * 3
            expected[source] = 0
            for target, via in permutations(set(range(3)) - {source}):
                options = []
                if (source, target) in costs:
                    options.append(costs[source, target])
                if (source, via) in costs and (via, target) in costs:
                    options.append(costs[source, via] + costs[via, target])
                expected[target] = min(options, default=None)
            assert steps[-1]["distances"] == expected
            settled = []
            for step in steps:
                node = step["node"]
                assert node not in settled
                assert step["distances"][node] == expected[node]
                parent = step["parents"][node]
                if node == source:
                    assert parent is None
                else:
                    assert parent in settled
                    assert expected[node] == expected[parent] + costs[parent, node]
                settled.append(node)
            assert len(settled) == sum(d is not None for d in expected)
