"""Recompute direct, bridge, path and adaptive retrieval on MuSiQue-Ans dev."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

from benchmarks.public_rag import chain_audit as prior
from benchmarks.public_rag import full_support_audit as support
from packages.knowledge.chain_adaptive import select_adaptive
from packages.knowledge.chain_rank import _cost


def _evaluate(row, position, bridge):
    baseline = prior._evaluate(row, position, bridge)
    passages = [
        bridge.Passage(str(p["idx"]), p["title"], p["paragraph_text"]) for p in row["paragraphs"]
    ]
    gold = {str(p["idx"]) for p in row["paragraphs"] if p["is_supporting"]}
    index = bridge.LocalIndex(passages)
    q = row["question"]
    start = perf_counter_ns()
    plan = select_adaptive(q, index, **prior.CHAIN_OPTIONS)
    elapsed = perf_counter_ns() - start
    ranked = list(plan.items)
    direct = bridge.LocalIndex(passages).rank(q)[: support.LIMIT]
    first = next((p for p in direct if _cost(p) + 1 <= support.CAP), None)
    if first is not None and (not ranked or first is not ranked[0]):
        raise ValueError("Direct anchor was displaced")
    if any(index.lookup[p.key] is not p for p in ranked) or len({p.key for p in ranked}) != len(
        ranked
    ):
        raise ValueError("Unexpected evidence")
    score = prior._score(q, ranked, gold, bridge)
    if score["delivered"] != len(ranked):
        raise ValueError("Adaptive passage was dropped during delivery")
    baseline["arms"]["adaptive"] = dict(score, rank_us=elapsed / 1000)
    baseline["route"] = plan.route
    baseline["anchor"] = first is not None
    baseline["anchor_gold"] = first is not None and first.key in gold
    return baseline


def _summarize(rows, *, samples=prior.SAMPLES):
    report = prior._summarize(rows, samples=samples, arm_names=(*prior.ARMS, "adaptive"))
    report["routing"] = dict(Counter(r["route"] for r in rows))
    report["protected"] = sum(r["anchor"] for r in rows)
    report["protected_support"] = sum(r["anchor_gold"] for r in rows)
    return report


def run(path: Path):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != support.DEV_SHA256:
        raise ValueError("Expected pinned official dev set")
    rows = [json.loads(line) for line in raw.splitlines()]
    if len(rows) != 2417 or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Missing or duplicate cases")
    groups = support._groups(rows)
    bridge = support._bridge()
    data = [dict(_evaluate(row, i, bridge), group_id=groups[i]) for i, row in enumerate(rows)]
    return dict(
        dataset="MuSiQue-Ans v1.0 dev",
        dev_sha256=support.DEV_SHA256,
        policy=prior.CHAIN_OPTIONS,
        bootstrap=dict(seed=prior.SEED, samples=prior.SAMPLES, confidence=0.95),
        all=_summarize(data),
        by_hops={str(h): _summarize([r for r in data if r["hops"] == h]) for h in (2, 3, 4)},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dev", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(args.dev)
    with args.output.open("x", encoding="utf8") as out:
        json.dump(result, out, indent=2, sort_keys=True)
        out.write("\n")
    print({arm: result["all"][arm]["complete"] for arm in (*prior.ARMS, "adaptive")})


if __name__ == "__main__":
    main()
