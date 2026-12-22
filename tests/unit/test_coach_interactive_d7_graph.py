"""Dijkstra frame contract and optional differential checks on synthetic graphs."""

from copy import deepcopy
from itertools import permutations
from random import Random

import pytest

from packages.core.interactive_graph import graph_steps


def _graph(size, edges, start=0):
    return {
        "type": "graph",
        "title": "最短路径",
        "nodes": list("ABCDEFGH"[:size]),
        "edges": edges,
        "start": start,
    }


def test_shorter_route_replaces_tentative_parent_without_extra_frame():
    block = _graph(4, [[0, 2, 9], [0, 1, 4], [1, 2, 2], [3, 1, 0]])
    original = deepcopy(block)
    steps = graph_steps(block)
    assert steps == [
        {"node": 0, "distances": [0, 4, 9, None], "parents": [None, 0, 0, None]},
        {"node": 1, "distances": [0, 4, 6, None], "parents": [None, 0, 1, None]},
        {"node": 2, "distances": [0, 4, 6, None], "parents": [None, 0, 1, None]},
    ]
    assert block == original
    assert steps[1]["distances"] is not steps[2]["distances"]
    assert steps[1]["parents"] is not steps[2]["parents"]


def test_ties_zero_cycle_and_newly_reachable_lower_index():
    edges = [[4, 3, 0], [4, 2, 0], [2, 1, 0], [1, 2, 0], [1, 4, 0], [2, 0, 5], [1, 0, 5]]
    steps = graph_steps(_graph(5, edges, start=4))
    assert [step["node"] for step in steps] == [4, 2, 1, 3, 0]
    assert steps[-1]["distances"] == [5, 0, 0, 0, 0]
    assert steps[-1]["parents"] == [2, 2, 4, 4, None]
    assert graph_steps(_graph(5, edges[::-1], start=4)) == steps


def test_sink_source_still_has_one_frame():
    assert graph_steps(_graph(2, [[0, 1, 5]], start=1)) == [
        {"node": 1, "distances": [None, 0], "parents": [None, None]}
    ]


def test_longest_simple_chain_at_maximum_weight():
    steps = graph_steps(_graph(8, [[i, i + 1, 999] for i in range(7)]))
    assert len(steps) == 8
    assert steps[-1]["distances"] == [999 * i for i in range(8)]
    assert steps[-1]["parents"] == [None, 0, 1, 2, 3, 4, 5, 6]


def test_networkx_distances_after_each_relaxation_round():
    nx = pytest.importorskip("networkx")
    rng = Random(146)
    for size in range(2, 9):
        pairs = list(permutations(range(size), 2))
        for count in (1, size, min(16, len(pairs))):
            edges = [[a, b, rng.choice((0, 1, 2, 999))] for a, b in rng.sample(pairs, count)]
            graph = nx.DiGraph()
            graph.add_nodes_from(range(size))
            graph.add_weighted_edges_from(edges)
            for start in range(size):
                steps = graph_steps(_graph(size, edges, start))
                final = nx.single_source_dijkstra_path_length(graph, start)
                assert len(steps) == len(final)
                # Only settled nodes have contributed outgoing edges to the current frame.
                partial = nx.DiGraph()
                partial.add_nodes_from(graph)
                settled = set()
                known = {start: 0}
                parents = [None] * size
                for step in steps:
                    node = min(known.keys() - settled, key=lambda i: (known[i], i))
                    assert step["node"] == node
                    settled.add(node)
                    partial.add_edges_from(graph.out_edges(node, data=True))
                    updated = nx.single_source_dijkstra_path_length(partial, start)
                    for target, distance in updated.items():
                        if target not in known or distance < known[target]:
                            parents[target] = node
                    assert step["distances"] == [updated.get(i) for i in range(size)]
                    assert step["parents"] == parents
                    known = updated
                assert known == final
