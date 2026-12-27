"""Offline three-arm MuSiQue-Ans dev audit. Citations are retrieved passage IDs.

Pre metrics describe the ranker's top four before common context admission.
Chain already considers bytes when selecting paths. Its internal omissions
count as ranking misses. Only losses at common admission count as budget losses.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from itertools import combinations
from pathlib import Path
from statistics import fmean
from time import perf_counter_ns

from benchmarks.public_rag import full_support_audit as support
from benchmarks.public_rag.scenario_metrics import paired_group_ci
from packages.knowledge.chain_rank import rank_chains

WEIGHTS = dict(support.ARMS)
ARMS = (*WEIGHTS, "chain")
SEED = 20261023
SAMPLES = 5000
CHAIN_OPTIONS = {"limit": support.LIMIT, "max_hops": 4, "max_bytes": support.CAP}


def _chain(index, question):
    return rank_chains(question, index, **CHAIN_OPTIONS)


def _score(question, ranked, gold, bridge):
    top = ranked[: support.LIMIT]
    before = {p.key for p in top}
    hits = len(before & gold)
    budget = {}

    def measure(query, records, cap):
        budget["pre_bytes"] = support._size(records)
        kept, meta = bridge.budget_context(query, records, cap)
        budget["delivered"] = len(kept)
        return kept, meta

    score = support._score(question, top, gold, measure)
    return {
        **score,
        **budget,
        "selected": len(top),
        "pre_precision": hits / len(top) if top else 0.0,
        "pre_recall": hits / len(gold),
        "pre_support_f1": 2 * hits / (len(top) + len(gold)),
        "ranking_miss": 1 - score["pre_complete"],
        "budget_loss": score["pre_complete"] - score["complete"],
    }


def _evaluate(row, position, bridge, candidate=_chain):
    """candidate(index, question) receives the same unlabeled LocalIndex as both baselines."""
    paragraphs = row["paragraphs"]
    hops = len(row["question_decomposition"])
    if row["answerable"] is not True or hops not in (2, 3, 4) or not 17 <= len(paragraphs) <= 20:
        raise ValueError("Invalid MuSiQue-Ans case")
    if any(type(p["idx"]) is not int or type(p["is_supporting"]) is not bool for p in paragraphs):
        raise ValueError("Invalid paragraph annotation")
    gold = {str(p["idx"]) for p in paragraphs if p["is_supporting"]}
    if not gold:
        raise ValueError("Missing support")
    question = row["question"]
    passages = [bridge.Passage(str(p["idx"]), p["title"], p["paragraph_text"]) for p in paragraphs]
    lookup = {p.key: p for p in passages}
    arms = {}
    # Rotate first position. Isolate mutable indexes and exclude common index construction.
    offset = position % len(ARMS)
    for name in ARMS[offset:] + ARMS[:offset]:
        index = bridge.LocalIndex(passages)
        start = perf_counter_ns()
        ranked = list(
            candidate(index, question)
            if name == "chain"
            else index.rank(question, weight=WEIGHTS[name])
        )
        elapsed = perf_counter_ns() - start
        if any(not isinstance(p, bridge.Passage) or lookup.get(p.key) != p for p in ranked):
            raise ValueError("Ranking contains an out-of-pool or altered passage")
        if len({p.key for p in ranked}) != len(ranked):
            raise ValueError("Duplicate ranked passage")
        arms[name] = _score(question, ranked, gold, bridge)
        arms[name]["rank_us"] = elapsed / 1000
    return {"query_id": position, "hops": hops, "pool": len(passages), "arms": arms}


def _pair(rows, baseline, candidate, metric, samples):
    ci = paired_group_ci(rows, metric, baseline, candidate, samples=samples, seed=SEED)
    deltas = [r["arms"][candidate][metric] - r["arms"][baseline][metric] for r in rows]
    return {
        "wins": sum(d > 0 for d in deltas),
        "losses": sum(d < 0 for d in deltas),
        "ties": deltas.count(0),
        "groups": ci["groups"],
        "inference_valid": ci["inference_valid"],
        "delta": round(ci["difference"], 9),
        "ci95": [round(ci[k], 9) for k in ("ci_low", "ci_high")],
    }


def _summarize(rows, *, samples=SAMPLES, arm_names=ARMS):
    report = {
        "n": len(rows),
        "pool_sizes": {str(k): v for k, v in sorted(Counter(r["pool"] for r in rows).items())},
        "paired": {
            f"{b}_vs_{a}": {
                metric: _pair(rows, a, b, metric, samples) for metric in ("complete", "support_f1")
            }
            for a, b in combinations(arm_names, 2)
        },
    }
    counts = ("pre_complete", "complete", "support_em", "ranking_miss", "budget_loss")
    for name in arm_names:
        scores = [r["arms"][name] for r in rows]
        times = sorted(s["rank_us"] for s in scores)
        report[name] = {
            **{k: sum(s[k] for s in scores) for k in counts},
            **{
                k: round(fmean(s[k] for s in scores), 9)
                for k in scores[0]
                if k not in counts and k != "rank_us"
            },
            "complete_rate": fmean(s["complete"] for s in scores),
            "max_bytes": max(s["bytes"] for s in scores),
            "rank_us": {
                "mean": round(fmean(times), 3),
                "p50": times[math.ceil(0.5 * len(times)) - 1],
                "p95": times[math.ceil(0.95 * len(times)) - 1],
            },
        }
    return report


def run(path: Path) -> dict:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != support.DEV_SHA256:
        raise ValueError("Expected unmodified official MuSiQue-Ans v1.0 dev JSONL")
    rows = [json.loads(line) for line in raw.splitlines()]
    if len(rows) != 2417 or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Missing or duplicate dev cases")
    groups = support._groups(rows)
    bridge = support._bridge()
    paired = [dict(_evaluate(row, i, bridge), group_id=groups[i]) for i, row in enumerate(rows)]
    return {
        "dataset": "MuSiQue-Ans v1.0 dev",
        "dev_sha256": support.DEV_SHA256,
        "candidate": "packages.knowledge.chain_rank.rank_chains",
        "policy": {
            "slots": support.LIMIT,
            "utf8_cap": support.CAP,
            "weights": WEIGHTS,
            "chain": CHAIN_OPTIONS,
            "chain_budget_aware_ranking": True,
        },
        "bootstrap": {"seed": SEED, "samples": SAMPLES, "confidence": 0.95},
        "all": _summarize(paired),
        "by_hops": {str(h): _summarize([r for r in paired if r["hops"] == h]) for h in (2, 3, 4)},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dev", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", type=Path)
    args = parser.parse_args()
    report = run(args.dev)
    if args.check and support._quality(report) != support._quality(
        json.loads(args.check.read_bytes())
    ):
        parser.error("Deterministic results differ from reference")
    payload = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            print(payload, file=stream)
    else:
        print(payload)


if __name__ == "__main__":
    main()
