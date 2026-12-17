"""Compare fixed MMR weights on the archived MuSiQue development candidates."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from hashlib import file_digest
from pathlib import Path

from benchmarks.experiments.e4_rag_e2e.mmr import mmr_top_k
from benchmarks.public_rag.musique_data import load_musique
from benchmarks.public_rag.scenario_metrics import evidence_metrics
from benchmarks.public_rag.scenario_runner import budget_context, chunks, select_context

ROOT = Path(__file__).resolve().parents[3]
DEV_CANDIDATES = (
    ROOT / "benchmarks/public_rag/results/scenario-rag-20261023/musique-dev-1/run.jsonl"
)
RELEVANCE_WEIGHTS = (0.25, 0.5, 0.75, 1.0)
TOP_K = 5
CAP_BYTES = 8000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError("A development result already exists at --output.")

    dataset = load_musique(args.dataset_dir, "train")
    queries = {row["query_id"]: row for row in dataset["queries"]}
    by_case = defaultdict(list)
    for document in dataset["documents"]:
        by_case[document["case_id"]].append(document)

    with DEV_CANDIDATES.open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    metrics = {weight: defaultdict(float) for weight in RELEVANCE_WEIGHTS}
    for case in rows:
        query = queries[case["query_id"]]
        units = by_case[query["case_id"]]
        all_chunks = chunks(units, heading=True)
        lookup = {chunk["chunk_id"]: chunk for chunk in all_chunks}
        ranked = [
            {**lookup[item["chunk_id"]], "rerank_score": item["rerank_score"]}
            for item in case["arms"]["heading_fill"]["rerank_ranking"]
        ]
        for weight in RELEVANCE_WEIGHTS:
            selected = mmr_top_k(ranked, relevance_weight=weight, top_k=TOP_K)
            context, budget = budget_context(
                query["query"], select_context(selected, all_chunks, units), cap=CAP_BYTES
            )
            result = evidence_metrics(
                query["evidence_sets"], list(dict.fromkeys(item["document_id"] for item in context))
            )
            totals = metrics[weight]
            totals["complete_cases"] += bool(result["complete_evidence_set"])
            totals["evidence_recall_sum"] += result["best_evidence_recall"]
            totals["evidence_bytes_sum"] += budget["evidence_bytes"]

    chosen = max(
        RELEVANCE_WEIGHTS,
        key=lambda weight: (
            metrics[weight]["complete_cases"], metrics[weight]["evidence_recall_sum"], weight
        ),
    )
    chosen_r2 = max(
        (weight for weight in RELEVANCE_WEIGHTS if weight < 1.0),
        key=lambda weight: (
            metrics[weight]["complete_cases"], metrics[weight]["evidence_recall_sum"], weight
        ),
    )
    with (args.dataset_dir / "musique_ans_v1.0_train.jsonl").open("rb") as stream:
        source_sha = file_digest(stream, "sha256").hexdigest()
    evidence = {
        "status": "DEV_EVIDENCE_ONLY",
        "dataset_split": "train",
        "dataset_sha256": source_sha,
        "candidate_source": DEV_CANDIDATES.relative_to(ROOT).as_posix(),
        "cases": len(rows),
        "generation_requests": 0,
        "relevance": "min–max normalized frozen rerank score per query",
        "redundancy": "maximum Jaccard similarity of casefolded body-token sets",
        "top_k": TOP_K,
        "context_byte_cap": CAP_BYTES,
        "selection_rule": "Maximize complete cases, then mean evidence recall, then weight.",
        "top_k_control_weight": 1.0,
        "best_weight_including_top_k_control": chosen,
        "distinct_r2_weight_selected_on_dev": chosen_r2,
        "sweep": [
            {
                "relevance_weight": weight,
                "complete_cases": int(scores["complete_cases"]),
                "mean_evidence_recall": scores["evidence_recall_sum"] / len(rows),
                "mean_evidence_bytes": scores["evidence_bytes_sum"] / len(rows),
            }
            for weight, scores in metrics.items()
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(evidence, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps(evidence, ensure_ascii=True))


if __name__ == "__main__":
    main()
