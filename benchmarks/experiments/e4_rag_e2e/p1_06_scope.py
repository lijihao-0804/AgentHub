"""Freeze E4.6 historical diagnosis and exposure-disjoint confirmation cohorts."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from pathlib import Path

from benchmarks.experiments.e4_rag_e2e import p1_05_scope as e45

SEED = 20261218
SAMPLE_SIZE = 40
E45_SCOPE = e45.DEFAULT_OUTPUT_DIR / e45.SCOPE_ARTIFACT_NAME
OUTPUT = e45.ROOT / "docs" / "reviews" / "evidence" / "exp-e46" / "scope.json"


def build_scope(data_dir: Path) -> dict:
    source = data_dir / e45.SOURCE_FILENAME
    source_hash = e45.sha256_file(source)
    if source_hash != e45.SOURCE_SHA256:
        raise ValueError("MuSiQue DEV file differs from the registered source")
    records = e45._read_dev_records(source)
    historical, old_confirmation, provenance = e45.load_exposed_query_ids(
        e45.DEFAULT_HISTORICAL_500_RUNS, e45.DEFAULT_INDEPENDENT_120_SCOPE
    )
    first_620 = historical | old_confirmation
    e45_ids = set(e45.validate_scope_file(E45_SCOPE)["selected_query_ids"])
    if len(e45_ids) != 100 or first_620 & e45_ids:
        raise ValueError("E4.5 confirmed IDs must be unique and disjoint from earlier exposures")
    exposed = first_620 | e45_ids
    isolation = e45.analyze_exclusions(records, exposed)
    by_id = isolation["records_by_id"]
    roots = isolation["root_by_id"]
    historical_ids = sorted(
        query_id for query_id in old_confirmation if e45._hop_count(by_id[query_id]) >= 3
    )
    available = isolation["eligible_records"]
    longer = sorted(record["id"] for record in available if e45._hop_count(record) >= 3)
    shorter = sorted(record["id"] for record in available if e45._hop_count(record) < 3)
    rng = random.Random(SEED)
    fresh_ids = sorted(
        longer + rng.sample(shorter, k=min(len(shorter), max(0, SAMPLE_SIZE - len(longer))))
    )
    if len(fresh_ids) < 10 or len(historical_ids) < 10:
        raise ValueError("each retained scope must support a ten-question pilot")
    exposed_roots = {roots[query_id] for query_id in exposed}
    exposed_subquestions = set().union(
        *(e45.question_subquestion_ids(by_id[query_id]) for query_id in exposed)
    )
    audit = {
        "exposed_query_overlap": len(set(fresh_ids) & exposed),
        "exposed_support_group_overlap": len({roots[q] for q in fresh_ids} & exposed_roots),
        "exposed_subquestion_overlap": sum(
            bool(e45.question_subquestion_ids(by_id[q]) & exposed_subquestions) for q in fresh_ids
        ),
    }
    if any(audit.values()):
        raise ValueError(f"E4.6 isolation audit failed: {audit}")

    def cohort(ids):
        by_hop = Counter(e45._hop_count(by_id[q]) for q in ids)
        quotas = e45.allocate_stratified_quotas(dict(by_hop), 10)
        pilot_rng = random.Random(SEED)
        pilot_ids = [
            query_id
            for hops, count in sorted(quotas.items())
            for query_id in pilot_rng.sample(
                [q for q in ids if e45._hop_count(by_id[q]) == hops], count
            )
        ]
        return {
            "query_ids": ids,
            "pilot_query_ids": sorted(pilot_ids),
            "query_ids_sha256": e45.canonical_sha256(ids),
            "support_group_by_query": {query_id: roots[query_id] for query_id in ids},
            "by_hop": dict(sorted(by_hop.items())),
        }

    return {
        "protocol": "e46-iterative-retrieval-scope-v1",
        "source_sha256": source_hash,
        "seed": SEED,
        "exposure_provenance": [
            *provenance,
            {"path": e45._relative_or_name(E45_SCOPE), "query_count": len(e45_ids),
             "sha256": e45.sha256_file(E45_SCOPE)},
        ],
        "exclusion": isolation["metrics"],
        "isolation_audit": audit,
        "eligible_by_hop": dict(sorted(Counter(e45._hop_count(r) for r in available).items())),
        "historical_diagnosis": cohort(historical_ids),
        "fresh_confirmation": cohort(fresh_ids),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=e45.DEFAULT_DATA_DIR)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    computed = build_scope(args.data_dir)
    if args.output.exists():
        if json.loads(args.output.read_text(encoding="utf-8")) != json.loads(json.dumps(computed)):
            raise ValueError("existing frozen scope differs from recomputed scope")
        return
    e45._write_json(args.output, computed)


if __name__ == "__main__":
    main()
