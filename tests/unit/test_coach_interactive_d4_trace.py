"""GET projection must agree with an independent, scan-based shortest path oracle."""

import json
from random import Random

import pytest

from packages.agent_runtime.interactive import project_interactive, resolve_interactive


def _scan(nodes, edges, start):
    remaining = set(range(len(nodes)))
    distances = [None] * len(nodes)
    parents = distances.copy()
    distances[start] = 0
    frames = []
    while reachable := [i for i in remaining if distances[i] is not None]:
        node = min(reachable, key=lambda i: (distances[i], i))
        remaining.remove(node)
        for source, target, weight in edges:
            if source != node or target not in remaining:
                continue
            candidate = distances[node] + weight
            if distances[target] is None or candidate < distances[target]:
                parents[target] = node
                distances[target] = candidate
        frames.append({"node": node, "distances": distances[:], "parents": parents[:]})
    return frames


@pytest.mark.parametrize("size", range(2, 9))
def test_get_only_projection_for_directed_graphs(size):
    rng = Random(size)
    nodes = list("ABCDEFGH"[:size])
    pairs = [(i, j) for i in range(size) for j in range(size) if i != j]
    for start in range(size):
        for count in {1, min(16, len(pairs))}:
            edges = [[i, j, rng.choice([0, 1, 999])] for i, j in rng.sample(pairs, count)]
            graph = dict(type="graph", title="距离", nodes=nodes, edges=edges, start=start)
            raw = {"v": 1, "blocks": [graph]}
            stored = resolve_interactive(json.dumps(raw), None)
            assert stored == raw
            projected = project_interactive(stored)
            assert stored == raw
            assert projected == {"v": 1, "blocks": [{**graph, "steps": _scan(nodes, edges, start)}]}
            assert resolve_interactive(json.dumps(projected), None) is None
            assert project_interactive(projected) is None


def test_zero_cycle_keeps_first_parent_and_stops_before_isolated_component():
    graph = {
        "type": "graph",
        "title": "等距",
        "nodes": list("ABCDE"),
        "edges": [[3, 2, 0], [3, 1, 0], [2, 1, 0], [1, 2, 0], [1, 0, 4], [2, 0, 4], [4, 0, 0]],
        "start": 3,
    }
    for edges in [graph["edges"], graph["edges"][::-1]]:
        view = project_interactive({"v": 1, "blocks": [{**graph, "edges": edges}]})
        steps = view["blocks"][0]["steps"]
        assert [step["node"] for step in steps] == [3, 1, 2, 0]
        assert steps[0]["distances"] == [None, 0, 0, 0, None]
        assert steps[-1]["parents"] == [1, 3, 3, None, None]


@pytest.mark.parametrize("active", [0, 1, -1, False, 0.0, "0"])
def test_trace_checks_active_against_each_frame(active):
    frames = [
        {"caption": "𠮷" * 80, "cells": [-999999, 999999], "active": 1},
        {"caption": "收束", "cells": ["𠮷" * 24], "active": active},
    ]
    trace = {"type": "trace", "title": "逐步推演", "frames": frames}
    bars = {"type": "bars", "title": "差值", "labels": ["值"], "values": [0]}
    view = {"v": 1, "blocks": [bars, trace]}
    expected = view if type(active) is int and active == 0 else None
    assert project_interactive(view) == expected
    assert resolve_interactive(json.dumps(view), None) == expected
