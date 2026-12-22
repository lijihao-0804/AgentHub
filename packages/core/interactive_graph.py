"""Deterministic Dijkstra frames for validated interactive graph blocks."""

from heapq import heappop, heappush


def graph_steps(block: dict) -> list[dict]:
    """Snapshot tentative distances and parents after each reachable node settles."""
    size = len(block["nodes"])
    outgoing: list[list[tuple[int, int]]] = [[] for _ in range(size)]
    for source, target, weight in block["edges"]:
        outgoing[source].append((target, weight))

    start = block["start"]
    distances: list[int | None] = [None] * size
    parents: list[int | None] = [None] * size
    distances[start] = 0
    # Tuple order breaks ties by node index, independent of edge insertion order.
    pending = [(0, start)]
    steps = []
    while pending:
        distance, node = heappop(pending)
        if distance != distances[node]:
            continue  # A shorter path superseded this entry.
        for target, weight in outgoing[node]:
            candidate = distance + weight
            previous = distances[target]
            # Strict improvement preserves the first parent, including on zero cycles.
            if previous is None or candidate < previous:
                distances[target] = candidate
                parents[target] = node
                heappush(pending, (candidate, target))
        steps.append({"node": node, "distances": distances.copy(), "parents": parents.copy()})
    return steps
