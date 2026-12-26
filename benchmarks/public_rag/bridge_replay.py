"""Budgeted paired MuSiQue-Ans replay. Read-only inputs and aggregate-only results."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from benchmarks.public_rag.bridge_trial import Passage, evaluate_one, summarize
from benchmarks.public_rag.musique_data import load_musique

WEIGHTS = (0.2, 0.5, 0.8)
LIMIT = 4
CAP = 4000
CORPUS = "15fa63794d18a94ce12411aca6e2327e65b6e83b0b1490efab3f1962e48abf3b"
COHORT = "73393f69f197190e6373968cb91f918a427fd53f65c256c3f4a0c4a4d93bbea8"


def frozen_cohort(root: Path) -> tuple[dict, dict]:
    """Resolve zero-based rows against exactly one public file, without vendoring it."""
    manifest = Path(__file__).with_name("bridge_cohort.csv").read_text(encoding="ascii")
    if hashlib.sha256(manifest.encode("ascii")).hexdigest() != COHORT:
        raise ValueError("Frozen selection changed")
    raw = (root / "musique_ans_v1.0_dev.jsonl").read_bytes()
    if hashlib.sha256(raw).hexdigest() != CORPUS:
        raise ValueError("Public corpus changed")
    ids = [json.loads(line)["id"] for line in raw.splitlines()]
    plan = {"dev": [], "test": [], "sha256": CORPUS}
    groups = {}
    for row in csv.DictReader(manifest.splitlines()):
        key = ids[int(row["row"])]
        plan[row["split"]].append(key)
        groups[key] = {
            "group_id": row["cluster"],
            "direct_history": row["direct_history"] == "1",
            "component_history": row["component_history"] == "1",
        }
    validate_plan(plan, groups)
    return plan, groups


def validate_plan(plan: dict, groups: dict) -> None:
    a, b = plan["dev"], plan["test"]
    if not a or not b or len(set(a + b)) != len(a + b) or set(groups) != set(a + b):
        raise ValueError("Missing, overlapping or duplicate cases")
    for record in groups.values():
        if not isinstance(record["group_id"], str) or not record["group_id"]:
            raise ValueError("Invalid evidence cluster")
        if any(type(record[k]) is not bool for k in ("direct_history", "component_history")):
            raise ValueError("Missing evidence history")
        if record["direct_history"] and not record["component_history"]:
            raise ValueError("Contradictory evidence history")
    if {groups[k]["group_id"] for k in a} & {groups[k]["group_id"] for k in b}:
        raise ValueError("Shared evidence cluster across splits")


def run(root: Path, plan: dict, groups: dict, *, split: str, weight: float | None = None) -> dict:
    validate_plan(plan, groups)
    if split == "dev" and weight is None:
        weights = WEIGHTS
    elif split == "test" and weight in WEIGHTS:
        weights = (weight,)
    else:
        raise ValueError("Confirm exactly one development setting")
    path = root / "musique_ans_v1.0_dev.jsonl"
    if hashlib.sha256(path.read_bytes()).hexdigest() != plan["sha256"]:
        raise ValueError("Public corpus changed")
    corpus = load_musique(root, "dev")
    indexed = {q["query_id"]: q for q in corpus["queries"]}
    if len(indexed) != len(corpus["queries"]):
        raise ValueError("Ambiguous MuSiQue IDs")
    documents = defaultdict(list)
    for p in corpus["documents"]:
        documents[p["case_id"]].append(Passage(p["document_id"], p["title"], p["text"]))
    arms = {"bm25": 0.0, **{str(x): x for x in weights}}
    rows = []
    for n, qid in enumerate(plan[split]):
        q = indexed[qid]
        if q["answerable"] is not True:
            raise ValueError("Require answerable questions with support labels")
        current = dict(reversed(arms.items())) if n % 2 else arms
        scores = evaluate_one(
            q["query"],
            documents[q["case_id"]],
            q["evidence_sets"],
            weights=current,
            cap=CAP,
            limit=LIMIT,
        )
        rows.append(dict(query_id=qid, hops=q["hops"], arms=scores, **groups[qid]))
    buckets = {"all": rows}
    if split == "test":
        for hop in sorted({r["hops"] for r in rows}):
            buckets[f"hop_{hop}"] = [r for r in rows if r["hops"] == hop]
        for name in ("direct_history", "component_history"):
            buckets["no_" + name] = [r for r in rows if not r[name]]
            buckets[name] = [r for r in rows if r[name]]
    report = {
        str(w): {k: summarize(bucket, "bm25", str(w)) for k, bucket in buckets.items() if bucket}
        for w in weights
    }
    return dict(split=split, bytes_cap=CAP, slots=LIMIT, corpus_hash=plan["sha256"], results=report)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("plan", type=Path, nargs="?")
    p.add_argument("groups", type=Path, nargs="?")
    p.add_argument("split", choices=("dev", "test"))
    p.add_argument("--weight", type=float, choices=WEIGHTS)
    args = p.parse_args()
    if (args.plan is None) != (args.groups is None):
        p.error("Supply both plan and groups, or neither for the frozen public cohort")
    if args.plan is None:
        plan, groups = frozen_cohort(args.root)
    else:
        plan = json.loads(args.plan.read_bytes())
        groups = json.loads(args.groups.read_bytes())
    report = run(
        args.root,
        plan,
        groups,
        split=args.split,
        weight=args.weight,
    )
    print(json.dumps(report, allow_nan=False, sort_keys=True))


if __name__ == "__main__":
    main()
