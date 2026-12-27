"""Reproduce guarded retrieval on official inputs, without a reader or network."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from benchmarks.public_rag import adaptive_scifact as sc
from benchmarks.public_rag import chain_audit as audit
from benchmarks.public_rag import full_support_audit as support
from benchmarks.public_rag.data import query_groups
from packages.knowledge.chain_adaptive import rank_adaptive
from packages.knowledge.chain_guarded import rank_guarded


def _compare(bridge, question, passages, gold, group, query_id, hops=None):
    pool = {id(p) for p in passages}
    if len(pool) != len({p.key for p in passages}) or len(pool) != len(passages) or not gold:
        raise ValueError("Ambiguous pool or missing relevance judgments")
    arms, first = {}, {}
    for key, ranker in (("adaptive", rank_adaptive), ("guarded", rank_guarded)):
        ranked = ranker(question, bridge.LocalIndex(passages), **audit.CHAIN_OPTIONS)
        members = {id(p) for p in ranked}
        if len(members) != len(ranked) or not members <= pool or len(ranked) > support.LIMIT:
            raise ValueError("Ranker escaped the local evidence pool")
        score, ids = sc._admit(question, ranked, gold, bridge)
        if len(ids) != len(ranked):
            raise ValueError("Unexpected budget truncation")
        arms[key] = {"complete": score["complete"]}
        first[key] = ids[:1]
    if first["adaptive"] != first["guarded"]:
        raise ValueError("First delivered anchor changed")
    return {"query_id": query_id, "group_id": group, "hops": hops, "arms": arms}


def _aggregate(rows, samples=audit.SAMPLES):
    return {
        "n": len(rows),
        **{k: sum(row["arms"][k]["complete"] for row in rows) for k in ("adaptive", "guarded")},
        **audit._pair(rows, "adaptive", "guarded", "complete", samples),
    }


def musique(path: Path) -> dict:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != support.DEV_SHA256:
        raise ValueError("Expected official MuSiQue-Ans v1.0 dev JSONL")
    data = [json.loads(line) for line in raw.splitlines()]
    groups = support._groups(data)
    bridge = support._bridge()
    rows = []
    for row, group in zip(data, groups, strict=True):
        paragraphs = row["paragraphs"]
        pool = [bridge.Passage(str(p["idx"]), p["title"], p["paragraph_text"]) for p in paragraphs]
        gold = {str(p["idx"]) for p in paragraphs if p["is_supporting"]}
        rows.append(
            _compare(
                bridge,
                row["question"],
                pool,
                gold,
                group,
                row["id"],
                len(row["question_decomposition"]),
            )
        )
    return {
        "all": _aggregate(rows),
        **{str(h): _aggregate([r for r in rows if r["hops"] == h]) for h in (2, 3, 4)},
    }


def scifact() -> dict:
    docs, questions, labels = sc._load("test")
    groups = query_groups(labels)
    bridge = support._bridge()
    index = bridge.WordBM25({k: (k, doc.retrieval_text) for k, doc in docs.items()})
    rows = []
    for key, gold in labels.items():
        hits = index.query(questions[key], limit=sc.sci.DEPTH)
        pool = [
            bridge.Passage(k, docs[k].title, docs[k].text)
            for k in (hit["document_id"] for hit in hits)
        ]
        rows.append(_compare(bridge, questions[key], pool, set(gold), groups[key], key))
    return _aggregate(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dev", type=Path)
    args = parser.parse_args()
    print(json.dumps({"musique": musique(args.dev), "scifact": scifact()}, allow_nan=False))
