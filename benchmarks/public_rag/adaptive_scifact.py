"""Offline SciFact source audit. Only --split test opens official TEST labels."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from statistics import fmean
from time import perf_counter_ns

from benchmarks.public_rag import chain_audit as audit
from benchmarks.public_rag import chain_scifact as sci
from benchmarks.public_rag import full_support_audit as support
from benchmarks.public_rag.data import _load_corpus, _load_qrels, query_groups
from packages.knowledge.chain_adaptive import rank_adaptive

# BEIR SciFact extracted files in acquisition.json. Queries mix both splits.
QUERIES = "8ff84a7c903f722981cd8d595c022660140c51867b27608a6d4910db86080313"
TEST = "0864bb985e0ca2367ba217977e72004d549054b2b06666ed9d4825ac7c21284c"
ARMS = (*audit.ARMS, "adaptive")


def _hashes(split):
    hashes = {**sci.HASHES, "queries.jsonl": QUERIES}
    if split == "test":
        del hashes["questions.jsonl"]
        hashes["test.tsv"] = TEST
    elif split != "train":
        raise ValueError("Unknown SciFact split")
    return hashes


def _load(split):
    hashes = _hashes(split)
    root = sci.DATA
    queries = root / "queries.jsonl"
    if hashlib.sha256(queries.read_bytes()).hexdigest() != QUERIES:
        raise ValueError("SciFact queries mismatch")
    if split == "train":
        return sci._load()

    corpus = root / "corpus.jsonl"
    train, test = root / "qrels/train.tsv", root / "qrels/test.tsv"
    for path in (corpus, train, test):
        if hashlib.sha256(path.read_bytes()).hexdigest() != hashes[path.name]:
            raise ValueError("SciFact source mismatch")
    docs = _load_corpus(corpus)
    labels = _load_qrels(test)
    if len(docs) != 5183 or len(labels) != 300 or labels.keys() & _load_qrels(train).keys():
        raise ValueError("Invalid BEIR TEST cohort or TRAIN overlap")
    gold = {q: {k: v for k, v in row.items() if v > 0} for q, row in labels.items()}
    if any(not row or not row.keys() <= docs.keys() for row in gold.values()):
        raise ValueError("Invalid TEST positives")
    with queries.open("rb") as stream:
        questions = sci._questions(stream, gold)
    return docs, questions, gold


def _rank(name, index, question):
    if name == "adaptive":
        return rank_adaptive(question, index, **audit.CHAIN_OPTIONS)
    if name == "chain":
        return audit._chain(index, question)
    return index.rank(question, weight=audit.WEIGHTS[name])


def _evaluate(question, pool, gold, position, group, bridge):
    lookup = {p.key: p for p in pool}
    if not gold or len(lookup) != len(pool) or len(pool) > sci.DEPTH:
        raise ValueError("Invalid labels or candidate pool")
    arms, delivered = {}, {}
    offset = position % len(ARMS)
    for name in ARMS[offset:] + ARMS[:offset]:
        index = bridge.LocalIndex(pool) if pool else None
        start = perf_counter_ns()
        ranked = list(_rank(name, index, question)) if index else []
        elapsed = perf_counter_ns() - start
        if len({p.key for p in ranked}) != len(ranked) or any(
            lookup.get(p.key) != p for p in ranked
        ):
            raise ValueError("Ranking changed the authorized pool")
        score, kept = _admit(question, ranked[: support.LIMIT], gold, bridge)
        delivered[name] = kept
        arms[name] = dict(score, rank_us=elapsed / 1000)

    first = delivered["bm25"][:1]
    for name, kept in delivered.items():
        lost = int(bool(first) and first[0] not in kept)
        arms[name].update(
            bm25_first_lost=lost,
            bm25_first_positive_lost=lost * int(bool(gold.intersection(first))),
            bm25_first_displaced=int(bool(first) and kept[:1] != first),
        )
    return {
        "query_id": position,
        "group_id": group,
        "positives": len(gold),
        "pool_hits": len(gold.intersection(lookup)),
        "pool_miss": int(not gold <= lookup.keys()),
        "bm25_first_delivered": int(bool(first)),
        "bm25_first_positive": int(bool(gold.intersection(first))),
        "arms": arms,
    }


def _admit(question, top, gold, bridge):
    kept = []

    def measure(query, records, cap):
        admitted, meta = bridge.budget_context(query, records, cap)
        keys = {r["id"]: p.key for r, p in zip(records, top, strict=True)}
        kept.extend(keys[r["id"]] for r in admitted)
        return admitted, meta

    score = support._score(question, top, gold, measure)
    before = len(gold.intersection(p.key for p in top))
    after = len(gold.intersection(kept))
    score.update(
        hit=int(after > 0),
        first_hit=int(bool(kept) and kept[0] in gold),
        budget_loss=score["pre_complete"] - score["complete"],
        budget_hits_lost=before - after,
        budget_degraded=int(before > after),
    )
    return score, kept


def _pair(rows, base, metric, samples):
    pair = audit._pair(rows, base, "adaptive", metric, samples)
    if metric in ("budget_loss", "rank_us"):
        pair["wins"], pair["losses"] = pair["losses"], pair["wins"]
    return pair


def _summary(rows, samples):
    if not rows:
        return {"n": 0}
    counts = ("positives", "pool_hits", "pool_miss", "bm25_first_delivered", "bm25_first_positive")
    result = {"n": len(rows), **{k: sum(r[k] for r in rows) for k in counts}}
    for name in ARMS:
        scores = [r["arms"][name] for r in rows]
        times = sorted(s["rank_us"] for s in scores)
        totals = (
            "hit",
            "first_hit",
            "pre_complete",
            "complete",
            "budget_loss",
            "budget_degraded",
            "budget_hits_lost",
            "bm25_first_lost",
            "bm25_first_positive_lost",
            "bm25_first_displaced",
        )
        arm = {k: sum(s[k] for s in scores) for k in totals}
        arm["ranking_miss"] = len(rows) - result["pool_miss"] - arm["pre_complete"]
        result[name] = {
            **arm,
            **{k + "_rate": arm[k] / len(rows) for k in ("hit", "first_hit", "complete")},
            **{k: fmean(s[k] for s in scores) for k in ("support_f1", "recall", "bytes")},
            "max_bytes": max(s["bytes"] for s in scores),
            "rank_us": {
                "mean": fmean(times),
                "p50": times[math.ceil(len(times) * 0.5) - 1],
                "p95": times[math.ceil(len(times) * 0.95) - 1],
            },
        }
    result["paired"] = {
        f"adaptive_vs_{base}": {
            k: _pair(rows, base, k, samples)
            for k in ("hit", "first_hit", "complete", "support_f1", "budget_loss", "rank_us")
        }
        for base in audit.ARMS
    }
    return result


def run(split="train", *, samples=audit.SAMPLES):
    docs, questions, gold = _load(split)
    groups = query_groups(gold)
    bridge = support._bridge()
    index = bridge.WordBM25({k: (k, doc.retrieval_text) for k, doc in docs.items()})
    rows = []
    for position, key in enumerate(gold):
        question = questions[key]
        hits = index.query(question, limit=sci.DEPTH)
        pool = [
            bridge.Passage(k, docs[k].title, docs[k].text)
            for k in (hit["document_id"] for hit in hits)
        ]
        rows.append(_evaluate(question, pool, set(gold[key]), position, groups[key], bridge))
    return {
        "dataset": "SciFact exposed TRAIN 553" if split == "train" else "BEIR SciFact TEST 300",
        "sha256": _hashes(split),
        "policy": {
            "pool": "corpus WordBM25, whole title and abstract",
            "depth": sci.DEPTH,
            "weights": audit.WEIGHTS,
            "chain_and_adaptive": audit.CHAIN_OPTIONS,
            "slots": support.LIMIT,
            "utf8_cap": support.CAP,
            "hit": "any delivered positive; first_hit considers delivered slot one only",
            "complete": "all positive documents delivered, not sentence rationales",
            "bm25_first_lost": "first admitted BM25 source absent anywhere after admission",
            "bm25_first_displaced": "first admitted BM25 source no longer first, including lost",
            "budget_loss": "complete top-k became incomplete at common admission",
            "budget_degraded": "any positive dropped at admission; internal omissions are ranking",
            "rank_us": "ranking only, excludes shortlist, index build and admission",
            "paired": "adaptive minus baseline; lower budget_loss and rank_us win",
        },
        "bootstrap": {"seed": audit.SEED, "samples": samples, "groups": "shared positive"},
        "all": _summary(rows, samples),
        "single": _summary([r for r in rows if r["positives"] == 1], samples),
        "multi": _summary([r for r in rows if r["positives"] > 1], samples),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("train", "test"), default="train")
    print(json.dumps(run(parser.parse_args().split), indent=2, allow_nan=False))
