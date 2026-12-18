"""Freeze E4.7 diagnostic and exposure-disjoint confirmation query IDs."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from pathlib import Path
from typing import Any

from benchmarks.experiments.e4_rag_e2e import p1_05_scope as e45

SEED = 20261219
FRESH_COUNT = 40
PILOT_COUNT = 10
E46_SCOPE = e45.ROOT / "docs/reviews/evidence/exp-e46/scope.json"
OUTPUT = e45.ROOT / ".scratch/wave4-task2/r6-scope-v3.json"


def build_scope(data_dir: Path, e46_scope_path: Path = E46_SCOPE) -> dict[str, Any]:
    source = data_dir / e45.SOURCE_FILENAME
    if e45.sha256_file(source) != e45.SOURCE_SHA256:
        raise ValueError("MuSiQue DEV source differs from the registered dataset")
    records = e45._read_dev_records(source)
    historical, independent, provenance = e45.load_exposed_query_ids(
        e45.DEFAULT_HISTORICAL_500_RUNS, e45.DEFAULT_INDEPENDENT_120_SCOPE
    )
    e45_scope_path = e45.DEFAULT_OUTPUT_DIR / e45.SCOPE_ARTIFACT_NAME
    e45_ids = set(e45.validate_scope_file(e45_scope_path)["selected_query_ids"])
    e46_scope = json.loads(e46_scope_path.read_text(encoding="utf-8"))
    e46_fresh = set(e46_scope["fresh_confirmation"]["query_ids"])
    e46_historical = list(e46_scope["historical_diagnosis"]["query_ids"])
    if len(e46_fresh) != 40 or len(e46_historical) != 60:
        raise ValueError("E4.6 scope must contain its frozen 40/60 cohorts")
    exposures = historical | independent | e45_ids | e46_fresh
    if len(exposures) != 760:
        raise ValueError(f"expected 760 distinct prior exposures, found {len(exposures)}")
    isolation = e45.analyze_exclusions(records, exposures)
    by_id = isolation["records_by_id"]
    roots = isolation["root_by_id"]
    diagnostic = sorted(e46_historical)
    if any(query_id not in by_id or e45._hop_count(by_id[query_id]) < 3 for query_id in diagnostic):
        raise ValueError("E4.6 diagnostic cohort must remain historical 3/4-hop data")
    eligible_two_hop = sorted(
        record["id"] for record in isolation["eligible_records"] if e45._hop_count(record) == 2
    )
    eligible_other = [
        record["id"] for record in isolation["eligible_records"] if e45._hop_count(record) != 2
    ]
    if eligible_other:
        raise ValueError("fresh scope must report all-hop eligibility before sampling")
    if len(eligible_two_hop) < FRESH_COUNT:
        raise ValueError("fewer than 40 exposure-disjoint two-hop questions remain")
    fresh = sorted(random.Random(SEED).sample(eligible_two_hop, FRESH_COUNT))
    diagnostic_pilot = _stratified_pilot(diagnostic, by_id, PILOT_COUNT, SEED + 1)
    fresh_pilot = _stratified_pilot(fresh, by_id, PILOT_COUNT, SEED + 2)

    exposed_roots = {roots[query_id] for query_id in exposures}
    exposed_subquestions = set().union(
        *(e45.question_subquestion_ids(by_id[query_id]) for query_id in exposures)
    )
    audit = {
        "prior_distinct_query_exposures": len(exposures),
        "fresh_query_overlap": len(set(fresh) & exposures),
        "fresh_support_group_overlap": len({roots[q] for q in fresh} & exposed_roots),
        "fresh_subquestion_overlap": sum(
            bool(e45.question_subquestion_ids(by_id[q]) & exposed_subquestions) for q in fresh
        ),
    }
    if any(value for key, value in audit.items() if key != "prior_distinct_query_exposures"):
        raise ValueError(f"fresh confirmation isolation failed: {audit}")

    def cohort(ids: list[str], pilot: list[str]) -> dict[str, Any]:
        return {
            "query_ids": ids,
            "pilot_query_ids": pilot,
            "pilot_query_ids_sha256": e45.canonical_sha256(pilot),
            "query_ids_sha256": e45.canonical_sha256(ids),
            "support_group_by_query": {query_id: roots[query_id] for query_id in ids},
            "by_hop": dict(sorted(Counter(e45._hop_count(by_id[q]) for q in ids).items())),
        }

    return {
        "protocol": "e47-per-hop-rerank-scope-v3-stratified-pilot-hashes",
        "freeze_status": "FROZEN_NO_PROVIDER_DISPATCH",
        "source_sha256": e45.SOURCE_SHA256,
        "seed": SEED,
        "exposure_provenance": [
            *provenance,
            {
                "path": e45._relative_or_name(e45_scope_path),
                "query_count": len(e45_ids),
                "sha256": e45.sha256_file(e45_scope_path),
            },
            {
                "path": e45._relative_or_name(e46_scope_path),
                "fresh_query_count": len(e46_fresh),
                "historical_diagnostic_count": len(e46_historical),
                "sha256": e45.sha256_file(e46_scope_path),
            },
        ],
        "historical_diagnosis": cohort(diagnostic, diagnostic_pilot),
        "fresh_confirmation": cohort(fresh, fresh_pilot),
        "eligible_fresh_by_hop": dict(
            sorted(
                Counter(e45._hop_count(record) for record in isolation["eligible_records"]).items()
            )
        ),
        "exclusion_metrics": isolation["metrics"],
        "isolation_audit": audit,
        "fresh_high_hop_generalization": "NOT_AVAILABLE_NO_ELIGIBLE_3_OR_4_HOP_QUESTIONS",
    }


def _stratified_pilot(
    query_ids: list[str], records_by_id: dict[str, dict[str, Any]], count: int, seed: int
) -> list[str]:
    counts = Counter(e45._hop_count(records_by_id[query_id]) for query_id in query_ids)
    quotas = e45.allocate_stratified_quotas(dict(counts), count)
    rng = random.Random(seed)
    pilot = [
        query_id
        for hop, quota in sorted(quotas.items())
        for query_id in rng.sample(
            [query_id for query_id in query_ids if e45._hop_count(records_by_id[query_id]) == hop],
            quota,
        )
    ]
    return sorted(pilot)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir", type=Path, default=e45.ROOT / ".scratch/e4-musique-source-20261217"
    )
    parser.add_argument("--e46-scope", type=Path, default=E46_SCOPE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    scope = build_scope(args.data_dir, args.e46_scope)
    if args.output.exists():
        normalized = json.loads(json.dumps(scope))
        if json.loads(args.output.read_text(encoding="utf-8")) != normalized:
            raise ValueError("frozen E4.7 scope differs from recomputed audit")
        return
    e45._write_json(args.output, scope)


if __name__ == "__main__":
    main()
