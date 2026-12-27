"""Offline source retrieval on the previously exposed 553 SciFact TRAIN claims.

One whole title/abstract per passage. The shared BM25 shortlist never uses qrels.
The old RRF/BGE top five raw chunks and alternative sentence-set coverage are
different endpoints. Neither those chunks nor their hits supply our candidates.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from pathlib import Path
from time import perf_counter_ns

from benchmarks.public_rag import chain_audit as audit
from benchmarks.public_rag import full_support_audit as support
from benchmarks.public_rag.data import _load_corpus, query_groups

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data/external/rag-public-20261021/scifact/extracted/scifact"
COHORT = Path(__file__).parent / "experiments/scifact_retrieval_rebuild/results/questions.jsonl"
HASHES = {
    "questions.jsonl": "7e532d02c35a5cd9530ecd2072f106c247c18f23fd67905b4d181b65ca91785f",
    "train.tsv": "a53f2114831916c096b6c37d9e54da68cef4efdcdbd5ed46533601af972acf1d",
    "corpus.jsonl": "dec31c8182f3d744c7d2c09423756fd1d17cbef75808db13ba01cc0aab4d1ac6",
}
DEPTH = 20


def _questions(lines, allowed):
    """The BEIR file is mixed. Decode only records on the frozen TRAIN allowlist."""
    selected = {}
    for line in lines:
        match = re.match(rb'^\s*\{\s*"_id"\s*:\s*"([0-9]+)"', line)
        if not match:
            raise ValueError("Expected leading numeric BEIR identifier")
        key = match[1].decode("ascii")
        if key not in allowed:
            continue
        row = json.loads(line)
        if key in selected or row["_id"] != key or not row["text"].strip():
            raise ValueError("Invalid or duplicate selected question")
        selected[key] = row["text"]
    if set(selected) != set(allowed):
        raise ValueError("Incomplete TRAIN cohort")
    return selected


def _load():
    train = DATA / "qrels/train.tsv"
    corpus = DATA / "corpus.jsonl"
    for path in (COHORT, train, corpus):
        raw = path.read_bytes()
        if path == COHORT:
            raw = raw.replace(b"\r\n", b"\n")
        if hashlib.sha256(raw).hexdigest() != HASHES[path.name]:
            raise ValueError("SciFact source mismatch")
    frozen = [json.loads(line) for line in COHORT.read_bytes().splitlines()]
    gold = {row["query"]: {} for row in frozen}
    if len(frozen) != 553 or len(gold) != 553:
        raise ValueError("Changed historical cohort")
    with train.open(encoding="utf8") as stream:
        for row in csv.DictReader(stream, delimiter="\t"):
            key = row["query-id"]
            if key in gold and int(row["score"]) > 0:
                gold[key][row["corpus-id"]] = int(row["score"])
    docs = _load_corpus(corpus)
    for row in frozen:
        labels = gold[row["query"]]
        if not labels or set(row["gold"]) != labels.keys() or not labels.keys() <= docs.keys():
            raise ValueError("Unverified TRAIN sources")
    with (DATA / "queries.jsonl").open("rb") as stream:
        questions = _questions(stream, gold)
    return docs, questions, gold


def _evaluate(question, pool, gold, position, group, bridge):
    lookup = {p.key: p for p in pool}
    if not gold or len(lookup) != len(pool) or len(pool) > DEPTH:
        raise ValueError("Invalid labels or candidate pool")
    arms = {}
    offset = position % len(audit.ARMS)
    for name in audit.ARMS[offset:] + audit.ARMS[:offset]:
        index = bridge.LocalIndex(pool) if pool else None
        start = perf_counter_ns()
        if index is None:
            ranked = []
        elif name == "chain":
            ranked = audit._chain(index, question)
        else:
            ranked = index.rank(question, weight=audit.WEIGHTS[name])
        elapsed = perf_counter_ns() - start
        if len({p.key for p in ranked}) != len(ranked) or any(
            lookup.get(p.key) != p for p in ranked
        ):
            raise ValueError("Ranking changed the authorized pool")
        score = audit._score(question, ranked, gold, bridge)
        score["rank_us"] = elapsed / 1000
        arms[name] = score
    return {
        "query_id": position,
        "group_id": group,
        "pool": len(pool),
        "pool_complete": int(gold <= lookup.keys()),
        "pool_hits": len(gold & lookup.keys()),
        "positives": len(gold),
        "arms": arms,
    }


def _summary(rows, *, samples=audit.SAMPLES):
    report = audit._summarize(rows, samples=samples)
    report["positives"] = sum(row["positives"] for row in rows)
    report["pool_hits"] = sum(row["pool_hits"] for row in rows)
    report["pool_complete"] = sum(row["pool_complete"] for row in rows)
    report["pool_miss"] = len(rows) - report["pool_complete"]
    for arm in audit.ARMS:
        # Separate common first-stage misses from within-pool failures.
        report[arm]["ranking_miss"] -= report["pool_miss"]
    return report


def run():
    docs, questions, gold = _load()
    groups = query_groups(gold)
    bridge = support._bridge()
    index = bridge.WordBM25({k: (k, doc.retrieval_text) for k, doc in docs.items()})
    rows = []
    for position, key in enumerate(gold):
        question = questions[key]
        hits = index.query(question, limit=DEPTH)
        pool = [
            bridge.Passage(k, docs[k].title, docs[k].text)
            for k in (hit["document_id"] for hit in hits)
        ]
        rows.append(_evaluate(question, pool, set(gold[key]), position, groups[key], bridge))
    return {
        "dataset": "SciFact TRAIN, previously exposed 553",
        "sha256": HASHES,
        "selected_queries_sha256": hashlib.sha256(
            json.dumps([questions[k] for k in gold], ensure_ascii=False).encode()
        ).hexdigest(),
        "policy": {
            "unit": "whole title and abstract",
            "pool": "corpus WordBM25",
            "depth": DEPTH,
            "slots": support.LIMIT,
            "utf8_cap": support.CAP,
            "weights": audit.WEIGHTS,
            "chain": audit.CHAIN_OPTIONS,
            "rank_us": "excludes shortlist, index construction and common admission",
            "ranking_miss": "pool complete but top-k incomplete, including chain internal budget",
            "budget_loss": "complete top-k lost at common admission only",
            "complete": "all positive TRAIN sources, not historical top-five chunk rationales",
        },
        "bootstrap": {"seed": audit.SEED, "samples": audit.SAMPLES, "groups": "shared positive"},
        "all": _summary(rows),
    }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2, allow_nan=False))
