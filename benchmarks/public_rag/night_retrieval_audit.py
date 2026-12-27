"""Reproduce the secondary, group-separated MuSiQue retrieval audit without a provider."""

from __future__ import annotations

import json
from collections import Counter
from hashlib import sha256

from benchmarks.public_rag import night_reader as nr
from benchmarks.public_rag.chain_audit import _pair


def partitions(groups, hops):
    """Keep source-connected components together and balance relative counts by hop."""
    sizes = {g: Counter() for g in groups}
    for group, hop in zip(groups, hops, strict=True):
        sizes[group][hop] += 1
    totals = Counter(hops)
    diff = Counter()
    development = set()

    def priority(g):
        magnitude = sum((n / totals[h]) ** 2 for h, n in sizes[g].items())
        return -magnitude, sha256(f"robust:{g}".encode()).digest()

    for group in sorted(sizes, key=priority):
        gain = sum(diff[h] * n / totals[h] ** 2 for h, n in sizes[group].items())
        if gain <= 0:
            development.add(group)
            diff.update(sizes[group])
        else:
            diff.subtract(sizes[group])
    return ["dev" if g in development else "val" for g in groups]


def _measure(row, bridge):
    q = row["question"]
    pool = nr._pool(row, bridge)
    base = nr.reader.rank_guarded(q, bridge.LocalIndex(pool), **nr.reader.CHAIN_OPTIONS)
    choices = {
        "guarded": base,
        "linked": nr.select(q, pool, base),
        "protected": nr.protect_first(q, pool, base),
    }
    gold = {str(p["idx"]) for p in row["paragraphs"] if p["is_supporting"]}
    if not gold or not base or choices["protected"][0] is not base[0]:
        raise ValueError("Invalid support or unprotected first hit")
    arms = {}
    for key, selected in choices.items():
        _, visible = nr._render_exact(bridge, q, selected, nr.reader.POLICY)
        ids = set(visible.values())
        if ids != {p.key for p in selected} or len(ids) > nr.support.LIMIT:
            raise ValueError("Unmatched delivered evidence")
        arms[key] = {"complete": int(gold <= ids), "anchor": int(base[0].key in ids)}
    return arms


def summary(items):
    return {
        "n": len(items),
        "complete": {k: sum(r["arms"][k]["complete"] for r in items) for k in items[0]["arms"]},
        "anchor": {k: sum(r["arms"][k]["anchor"] for r in items) for k in items[0]["arms"]},
        "protected_vs_linked": _pair(items, "linked", "protected", "complete", 5000),
        "protected_vs_guarded": _pair(items, "guarded", "protected", "complete", 5000),
    }


def audit():
    rows = nr.load_dev()
    groups = nr.support._groups(rows)
    hops = [len(r["question_decomposition"]) for r in rows]
    parts = partitions(groups, hops)
    bridge = nr.support._bridge()
    buckets = {"dev": [], "val": []}
    for i, row in enumerate(rows):
        buckets[parts[i]].append(
            dict(query_id=str(i), group_id=groups[i], hops=hops[i], arms=_measure(row, bridge))
        )
    return {
        side: {str(h): summary([r for r in data if not h or r["hops"] == h]) for h in (0, 2, 3, 4)}
        for side, data in buckets.items()
    }


if __name__ == "__main__":
    print(json.dumps(audit(), sort_keys=True, indent=2))
