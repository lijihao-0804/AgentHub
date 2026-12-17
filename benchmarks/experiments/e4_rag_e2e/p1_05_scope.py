"""P1-05 isolation scope and local Qwen3 reranking artifact builder.

This module is intentionally offline. It parses MuSiQue dev labels only for
question exclusion, support-component isolation, and stratified reporting;
those fields never enter retrieval or reranker input. It makes no provider
API calls.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_DATA_DIR = ROOT / ".scratch" / "e4-musique-source-20261217"
DEFAULT_HISTORICAL_500_RUNS = (
    ROOT
    / "benchmarks"
    / "public_rag"
    / "results"
    / "scenario-rag-20261023"
    / "musique-confirm-1"
    / "run.jsonl",
    ROOT
    / "benchmarks"
    / "public_rag"
    / "results"
    / "consumer-rag-20261023"
    / "confirmation-candidates-1"
    / "run.jsonl",
)
DEFAULT_INDEPENDENT_120_SCOPE = (
    ROOT / "docs" / "reviews" / "evidence" / "exp-e4"
    / "independent-confirmation-scope-1214.json"
)
DEFAULT_OUTPUT_DIR = ROOT / "docs" / "reviews" / "evidence" / "exp-e45"
DEFAULT_QWEN_DIR = ROOT / ".scratch" / "e4-qwen3-reranker-0.6b-20261217"
DEFAULT_HF_CACHE = ROOT.parent / "hf_cache"
DEFAULT_RAW_OUTPUT_DIR = ROOT / ".scratch" / "e45-confirmation-rankings-20261218"
SCOPE_ARTIFACT_NAME = "p1_05_confirmation_scope.json"
RANKING_ARTIFACT_NAME = "p1_05_confirmation_rankings.json"
RANKING_PROVENANCE_NAME = "p1_05_confirmation_rerank_provenance.json"

SOURCE_FILENAME = "musique_ans_v1.0_dev.jsonl"
SOURCE_SHA256 = "15fa63794d18a94ce12411aca6e2327e65b6e83b0b1490efab3f1962e48abf3b"
EXPECTED_HISTORICAL_500_COUNTS = (300, 200)
EXPECTED_INDEPENDENT_120_COUNT = 120
DEFAULT_SAMPLE_SIZE = 100
DEFAULT_SELECTION_SEED = "agenthub-e45-confirmation-20261218-v1"
SCOPE_PROTOCOL = "exp-e45-confirmation-isolation-v1"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_sha256(value: Any) -> str:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _read_dev_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f"{path.name}:{line_number} is not a JSON object")
            query_id = record.get("id")
            if not isinstance(query_id, str) or not query_id:
                raise ValueError(f"{path.name}:{line_number} has no question id")
            if query_id in seen:
                raise ValueError(f"{path.name}:{line_number} duplicates {query_id}")
            seen.add(query_id)
            decomposition = record.get("question_decomposition")
            paragraphs = record.get("paragraphs")
            if not isinstance(decomposition, list) or not decomposition:
                raise ValueError(f"{path.name}:{line_number} has no decomposition")
            if not isinstance(paragraphs, list) or not paragraphs:
                raise ValueError(f"{path.name}:{line_number} has no paragraphs")
            records.append(record)
    return records


def _query_numeric_parts(query_id: str) -> set[str]:
    if "__" not in query_id:
        raise ValueError(f"invalid MuSiQue question id: {query_id}")
    suffix = query_id.split("__", 1)[1]
    parts = [part for part in suffix.split("_") if part]
    if not parts or any(not part.isdigit() for part in parts):
        raise ValueError(f"invalid MuSiQue question id: {query_id}")
    return set(parts)


def question_subquestion_ids(record: dict[str, Any]) -> frozenset[str]:
    """Return the question id components and every decomposition subquestion id."""
    query_id = record.get("id")
    if not isinstance(query_id, str) or not query_id:
        raise ValueError("question record has no id")
    ids = set(_query_numeric_parts(query_id))
    decomposition = record.get("question_decomposition")
    if not isinstance(decomposition, list):
        raise ValueError(f"{query_id} has no question decomposition")
    for item in decomposition:
        if not isinstance(item, dict):
            raise ValueError(f"{query_id} has a non-object decomposition entry")
        sub_id = item.get("id")
        if type(sub_id) is bool or not isinstance(sub_id, (int, str)):
            raise ValueError(f"{query_id} has an invalid decomposition id")
        text = str(sub_id)
        if not text.isdigit():
            raise ValueError(f"{query_id} has a non-numeric subquestion id: {sub_id!r}")
        ids.add(text)
    if not ids:
        raise ValueError(f"{query_id} has no usable subquestion ids")
    return frozenset(ids)


def _support_text_key(paragraph: dict[str, Any], query_id: str) -> str:
    text = paragraph.get("paragraph_text")
    if not isinstance(text, str):
        raise ValueError(f"{query_id} has a non-string supporting paragraph")
    key = " ".join(text.split()).casefold()
    if not key:
        raise ValueError(f"{query_id} has an empty supporting paragraph")
    return key


def support_components(records: list[dict[str, Any]]) -> list[list[str]]:
    """Connected components over exact normalized supporting-paragraph text."""
    parent = {record["id"]: record["id"] for record in records}

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            low, high = sorted((left_root, right_root))
            parent[high] = low

    by_text: defaultdict[str, set[str]] = defaultdict(set)
    for record in records:
        query_id = record["id"]
        for paragraph in record["paragraphs"]:
            supporting = paragraph.get("is_supporting")
            if not isinstance(supporting, bool):
                raise ValueError(f"{query_id} has invalid is_supporting")
            if supporting:
                by_text[_support_text_key(paragraph, query_id)].add(query_id)
    for query_ids in by_text.values():
        ordered = sorted(query_ids)
        for other in ordered[1:]:
            union(ordered[0], other)

    grouped: defaultdict[str, list[str]] = defaultdict(list)
    for record in records:
        grouped[find(record["id"])].append(record["id"])
    return [sorted(group) for group in grouped.values()]


def _load_query_ids_from_run(path: Path, expected_count: int) -> set[str]:
    query_ids: set[str] = set()
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict) or not isinstance(item.get("query_id"), str):
                raise ValueError(f"{path}:{line_number} has no query_id")
            query_ids.add(item["query_id"])
    if len(query_ids) != expected_count:
        raise ValueError(
            f"{path} exposes {len(query_ids)} query ids; expected {expected_count}"
        )
    return query_ids


def load_exposed_query_ids(
    historical_runs: tuple[Path, ...] | list[Path],
    independent_scope: Path,
) -> tuple[set[str], set[str], list[dict[str, Any]]]:
    if len(historical_runs) != len(EXPECTED_HISTORICAL_500_COUNTS):
        raise ValueError("historical exposure requires the frozen 300 and 200 runs")
    historical_ids: set[str] = set()
    provenance: list[dict[str, Any]] = []
    for path, expected in zip(
        historical_runs, EXPECTED_HISTORICAL_500_COUNTS, strict=True
    ):
        ids = _load_query_ids_from_run(path, expected)
        if historical_ids & ids:
            raise ValueError("historical run cohorts overlap each other")
        historical_ids |= ids
        provenance.append(
            {
                "path": _relative_or_name(path),
                "query_count": len(ids),
                "sha256": sha256_file(path),
            }
        )
    if len(historical_ids) != 500:
        raise ValueError(f"expected 500 unique historical query ids, got {len(historical_ids)}")

    scope = json.loads(independent_scope.read_text(encoding="utf-8"))
    selected = scope.get("selected_query_ids")
    if (
        scope.get("status") != "SAMPLE_FROZEN_NO_EXECUTION"
        or not isinstance(selected, list)
        or len(selected) != EXPECTED_INDEPENDENT_120_COUNT
        or len(set(selected)) != EXPECTED_INDEPENDENT_120_COUNT
    ):
        raise ValueError("registered independent-120 scope is not frozen as expected")
    independent_ids = set(selected)
    if historical_ids & independent_ids:
        raise ValueError("historical-500 and independent-120 query ids overlap")
    provenance.append(
        {
            "path": _relative_or_name(independent_scope),
            "query_count": len(independent_ids),
            "sha256": sha256_file(independent_scope),
        }
    )
    return historical_ids, independent_ids, provenance


def _relative_or_name(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return path.name


def analyze_exclusions(
    records: list[dict[str, Any]], exposed_ids: set[str]
) -> dict[str, Any]:
    by_id = {record["id"]: record for record in records}
    missing = exposed_ids - set(by_id)
    if missing:
        sample = sorted(missing)[:3]
        raise ValueError(f"exposed query ids absent from dev source: {sample}")

    exposed_subquestion_ids: set[str] = set()
    for query_id in exposed_ids:
        exposed_subquestion_ids.update(question_subquestion_ids(by_id[query_id]))

    components = support_components(records)
    root_by_id = {query_id: component[0] for component in components for query_id in component}
    exposed_roots = {root_by_id[query_id] for query_id in exposed_ids}
    support_members = {
        query_id for query_id, root in root_by_id.items() if root in exposed_roots
    }
    subquestion_matches = {
        record["id"]
        for record in records
        if question_subquestion_ids(record) & exposed_subquestion_ids
    }
    excluded = exposed_ids | support_members | subquestion_matches
    eligible = [record for record in records if record["id"] not in excluded]

    return {
        "records_by_id": by_id,
        "root_by_id": root_by_id,
        "eligible_records": eligible,
        "excluded_ids": excluded,
        "metrics": {
            "source_dev_questions": len(records),
            "exposed_query_ids_count": len(exposed_ids),
            "exposed_subquestion_ids_count": len(exposed_subquestion_ids),
            "support_components_total": len(components),
            "exposed_support_components": len(exposed_roots),
            "support_component_member_count": len(support_members),
            "support_component_only_count": len(support_members - exposed_ids),
            "subquestion_match_count": len(subquestion_matches),
            "subquestion_only_count": len(subquestion_matches - exposed_ids),
            "excluded_question_count": len(excluded),
            "eligible_question_count": len(eligible),
        },
    }


def _hop_count(record: dict[str, Any]) -> int:
    hops = len(record["question_decomposition"])
    if hops < 1:
        raise ValueError(f"{record['id']} has invalid hop count {hops}")
    return hops


def allocate_stratified_quotas(counts: dict[int, int], sample_size: int) -> dict[int, int]:
    """Allocate a deterministic sample with at least one item per non-empty stratum."""
    available = {hop: count for hop, count in counts.items() if count > 0}
    total = sum(available.values())
    if sample_size > total:
        raise ValueError("sample size exceeds eligible records")
    if sample_size < len(available):
        raise ValueError("sample size cannot cover every non-empty hop stratum")
    raw = {hop: sample_size * count / total for hop, count in available.items()}
    quotas = {
        hop: min(available[hop], max(1, int(value)))
        for hop, value in raw.items()
    }
    while sum(quotas.values()) < sample_size:
        candidates = [
            hop
            for hop in sorted(available)
            if quotas[hop] < available[hop]
        ]
        hop = max(candidates, key=lambda item: (raw[item] - quotas[item], -item))
        quotas[hop] += 1
    while sum(quotas.values()) > sample_size:
        candidates = [hop for hop in sorted(available) if quotas[hop] > 1]
        hop = min(candidates, key=lambda item: (raw[item] - quotas[item], item))
        quotas[hop] -= 1
    return quotas


def select_confirmation(
    eligible_records: list[dict[str, Any]],
    *,
    sample_size: int,
    seed: str,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int]]:
    grouped: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
    for record in eligible_records:
        grouped[_hop_count(record)].append(record)
    counts = {hop: len(items) for hop, items in grouped.items()}
    quotas = allocate_stratified_quotas(counts, sample_size)
    selected: list[dict[str, Any]] = []
    for hop in sorted(grouped):
        ordered = sorted(
            grouped[hop],
            key=lambda record: (
                hashlib.sha256(f"{seed}:{record['id']}".encode()).hexdigest(),
                record["id"],
            ),
        )
        selected.extend(ordered[: quotas[hop]])
    selected.sort(key=lambda record: record["id"])
    selected_by_hop = {
        str(hop): sum(_hop_count(record) == hop for record in selected)
        for hop in sorted(grouped)
    }
    available_by_hop = {str(hop): counts[hop] for hop in sorted(counts)}
    return selected, selected_by_hop, available_by_hop


def build_scope(
    *,
    data_dir: Path,
    historical_runs: tuple[Path, ...] | list[Path],
    independent_scope: Path,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    seed: str = DEFAULT_SELECTION_SEED,
) -> dict[str, Any]:
    source_path = data_dir / SOURCE_FILENAME
    source_sha = sha256_file(source_path)
    if source_sha != SOURCE_SHA256:
        raise ValueError(
            f"MuSiQue dev source SHA-256 mismatch: {source_sha} != {SOURCE_SHA256}"
        )
    records = _read_dev_records(source_path)
    historical_ids, independent_ids, provenance = load_exposed_query_ids(
        historical_runs, independent_scope
    )
    exposed = historical_ids | independent_ids
    analysis = analyze_exclusions(records, exposed)
    metrics = analysis["metrics"]
    selected_records, selected_by_hop, available_by_hop = select_confirmation(
        analysis["eligible_records"], sample_size=sample_size, seed=seed
    )
    if len(selected_records) != sample_size:
        raise ValueError(f"selected {len(selected_records)} records; expected {sample_size}")
    selected_ids = sorted(record["id"] for record in selected_records)
    root_by_id = analysis["root_by_id"]
    exposed_roots = {root_by_id[query_id] for query_id in exposed}
    selected_roots = {root_by_id[query_id] for query_id in selected_ids}
    exposed_subquestion_ids: set[str] = set()
    for query_id in exposed:
        exposed_subquestion_ids.update(
            question_subquestion_ids(analysis["records_by_id"][query_id])
        )
    selected_subquestion_overlap = [
        query_id
        for query_id in selected_ids
        if question_subquestion_ids(analysis["records_by_id"][query_id])
        & exposed_subquestion_ids
    ]
    audit = {
        "direct_exposed_query_overlap": len(set(selected_ids) & exposed),
        "subquestion_id_overlap": len(selected_subquestion_overlap),
        "support_component_overlap": len(selected_roots & exposed_roots),
        "excluded_overlap": len(set(selected_ids) & analysis["excluded_ids"]),
        "source_sha256_matches_registered": True,
        "all_selected_present_in_source": True,
        "gold_answers_used_for_ranking_or_selection": False,
        "hop_metadata_used_for_stratified_sampling": True,
        "support_labels_used_for_exclusion_only": True,
    }
    if any(
        audit[key]
        for key in (
            "direct_exposed_query_overlap",
            "subquestion_id_overlap",
            "support_component_overlap",
            "excluded_overlap",
        )
    ):
        raise ValueError(f"confirmation isolation violation: {audit}")

    return {
        "status": "SAMPLE_FROZEN_NO_EXECUTION",
        "protocol": SCOPE_PROTOCOL,
        "created_at_utc": datetime.now(UTC).isoformat(),
        "selection_seed": seed,
        "selection_method": (
            "Deterministic hop-stratified selection: minimum one eligible question per "
            "non-empty hop stratum, remaining quota by largest-remainder allocation; "
            "within each stratum order by SHA256(seed + ':' + query_id)."
        ),
        "sample_size_requested": sample_size,
        "sample_size_actual": len(selected_ids),
        "source": {
            "file": SOURCE_FILENAME,
            "sha256": source_sha,
            "registered_sha256": SOURCE_SHA256,
            "dev_question_count": len(records),
            "exposed_historical_500_plus_independent_120_count": len(exposed),
            "historical_500_count": len(historical_ids),
            "independent_120_count": len(independent_ids),
        },
        "exposure_provenance": provenance,
        "exclusion": metrics,
        "sampling": {
            "available_eligible_by_hop": available_by_hop,
            "selected_by_hop": selected_by_hop,
            "selected_count": len(selected_ids),
            "selected_unique_query_ids": len(set(selected_ids)),
            "selected_support_group_count": len(selected_roots),
            "selected_query_ids_sha256": canonical_sha256(selected_ids),
        },
        "selected_query_ids": selected_ids,
        "isolation_audit": audit,
    }


def build_local_rankings(
    *,
    scope_path: Path,
    data_dir: Path,
    qwen_dir: Path,
    output_path: Path,
    provenance_path: Path,
    hf_cache: Path,
) -> dict[str, Any]:
    """Build true BGE-M3 dense R0 and Qwen3 logit-difference R1 rankings."""
    from benchmarks.experiments.e4_rag_e2e.independent_confirmation_candidates import (
        BATCH_SIZE,
        CHUNK_CHARS,
        CHUNK_OVERLAP,
        QWEN_MODEL_ID,
        QWEN_REVISION,
        bge_snapshot,
        build_bge_rankings,
        load_qwen_reranker,
        load_unlabelled_cases,
        make_chunks,
        qwen_rank_cohort,
    )
    from benchmarks.public_rag.musique_data import load_musique
    from benchmarks.public_rag.scenario_runner import support_overlap_groups

    scope = validate_scope_file(scope_path)
    selected_ids = scope["selected_query_ids"]
    source_path = data_dir / SOURCE_FILENAME
    if sha256_file(source_path) != scope["source"]["sha256"]:
        raise ValueError("source dataset changed after scope freeze")

    queries, units_by_case = load_unlabelled_cases(data_dir)
    by_query_id = {query["query_id"]: case_id for case_id, query in queries.items()}
    if len(by_query_id) != len(queries):
        raise ValueError("selected cohort has ambiguous MuSiQue query IDs")
    missing = set(selected_ids) - set(by_query_id)
    if missing:
        raise ValueError(f"selected ids absent from source: {sorted(missing)[:3]}")
    selected_queries = {
        by_query_id[query_id]: queries[by_query_id[query_id]] for query_id in selected_ids
    }
    selected_units = {
        case_id: units_by_case[case_id] for case_id in selected_queries
    }
    chunks_by_case = {
        case_id: {chunk["chunk_id"]: chunk for chunk in make_chunks(units)}
        for case_id, units in selected_units.items()
    }

    snapshot, revision = bge_snapshot(hf_cache)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder

    started = time.perf_counter()
    embedder = BgeM3DenseEmbedder(
        model_name=str(snapshot),
        device="cuda",
        batch_size=BATCH_SIZE,
        expected_dimension=1024,
    )
    embedder.warm()
    r0_rankings, bge_seconds = build_bge_rankings(
        embedder, selected_queries, selected_units
    )
    del embedder
    gc.collect()
    try:
        import torch

        torch.cuda.empty_cache()
    except Exception:
        pass

    input_rows = []
    for query_id in selected_ids:
        case_id = by_query_id[query_id]
        input_rows.append(
            {
                "query_id": query_id,
                "case_id": case_id,
                "query": selected_queries[case_id]["query"],
                "arms": {"plain_small": {"rerank_ranking": r0_rankings[case_id]}},
            }
        )
    torch_module, tokenizer, model, token_no, token_yes, qwen_sha = load_qwen_reranker(
        qwen_dir
    )
    qwen_rows, qwen_seconds = qwen_rank_cohort(
        torch_module,
        tokenizer,
        model,
        token_no,
        token_yes,
        input_rows,
        chunks_by_case,
    )
    del model
    if torch_module is not None:
        torch_module.cuda.empty_cache()

    loaded = load_musique(data_dir, "dev", variant="ans")
    groups = support_overlap_groups(loaded["queries"], loaded["documents"])
    candidates = []
    for row in qwen_rows:
        case_id = by_query_id[row["query_id"]]
        candidates.append(
            {
                "query_id": row["query_id"],
                "case_id": case_id,
                "group_id": groups[case_id],
                "arms": row["arms"],
            }
        )
    candidates.sort(key=lambda row: row["query_id"])
    candidate_sha = canonical_sha256(candidates)
    payload = {
        "status": "CONFIRMATION_RANKINGS_FROZEN",
        "protocol": "exp-e45-confirmation-rankings-v1",
        "scope": f"confirmation-{len(candidates)}-20261218",
        "created_at_utc": datetime.now(UTC).isoformat(),
        "scope_artifact": _relative_or_name(scope_path),
        "scope_sha256": sha256_file(scope_path),
        "scope_protocol": scope["protocol"],
        "source": SOURCE_FILENAME,
        "source_sha256": sha256_file(source_path),
        "r0_selection": "bge_dense_only",
        "r1_selection": "qwen3_rerank",
        "candidate_sha256": candidate_sha,
        "candidate_sha256_basis": (
            "canonical UTF-8 JSON of the candidates array with sorted object keys "
            "and compact separators"
        ),
        "candidate_count": len(candidates),
        "models": {
            "r0": {
                "model": "BAAI/bge-m3",
                "revision": revision,
                "snapshot_sha256_basis": "modules.json file digest",
                "snapshot_modules_sha256": sha256_file(snapshot / "modules.json"),
                "score_semantics": "normalized BGE-M3 dense dot product",
                "top_k_chunks": len(r0_rankings[by_query_id[selected_ids[0]]]),
                "chunk_chars": CHUNK_CHARS,
                "chunk_overlap_chars": CHUNK_OVERLAP,
                "batch_size": BATCH_SIZE,
                "heading_prefix": False,
            },
            "r1": {
                "model": QWEN_MODEL_ID,
                "revision": QWEN_REVISION,
                "weights_sha256": qwen_sha,
                "score_semantics": "yes-minus-no final-token raw logit difference",
                "instruction": (
                    "Given a web search query, retrieve relevant passages "
                    "that answer the query"
                ),
                "max_length": 8192,
                "batch_size": 4,
                "dtype": "float16",
                "logits_to_keep": 1,
            },
        },
        "timing_seconds": {
            "device": "cuda",
            "bge_embedding_and_ranking": round(bge_seconds, 3),
            "qwen3_reranking": round(qwen_seconds, 3),
            "total_local_inference": round(time.perf_counter() - started, 3),
        },
        "paid_api_calls": 0,
        "candidates": candidates,
    }
    _write_json(output_path, payload)
    provenance = build_rerank_provenance(
        scope_path=scope_path,
        raw_path=output_path,
        raw_payload=payload,
        scope=scope,
    )
    _write_json(provenance_path, provenance)
    return {
        "raw_output": str(output_path),
        "provenance_output": str(provenance_path),
        "candidate_count": len(candidates),
        "candidate_sha256": candidate_sha,
        "raw_file_sha256": provenance["raw_rankings_file_sha256"],
        "timing_seconds": payload["timing_seconds"],
        "qa_denominator_by_hop": scope["sampling"]["selected_by_hop"],
        "paid_api_calls": 0,
    }


def build_rerank_provenance(
    *,
    scope_path: Path,
    raw_path: Path,
    raw_payload: dict[str, Any],
    scope: dict[str, Any],
) -> dict[str, Any]:
    """Aggregate compact rerank provenance without any query or passage text."""
    candidates = raw_payload.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != raw_payload.get(
        "candidate_count"
    ):
        raise ValueError("raw ranking payload has an invalid candidate array")
    if len(candidates) != scope.get("sample_size_actual"):
        raise ValueError("raw ranking candidate count differs from the frozen scope")
    candidate_sha = canonical_sha256(candidates)
    if candidate_sha != raw_payload.get("candidate_sha256"):
        raise ValueError("raw ranking candidate SHA-256 does not match its payload")
    scope_sha = sha256_file(scope_path)
    if raw_payload.get("scope_sha256") != scope_sha:
        raise ValueError("raw ranking scope SHA-256 differs from the frozen scope file")

    depth: int | None = None
    for row in candidates:
        arms = row.get("arms", {})
        r0 = arms.get("plain_small", {}).get("rerank_ranking")
        r1 = arms.get("qwen3_rerank", {}).get("rerank_ranking")
        if not isinstance(r0, list) or not isinstance(r1, list) or len(r0) != len(r1):
            raise ValueError("raw ranking candidate has mismatched retrieval arms")
        if depth is None:
            depth = len(r0)
        elif depth != len(r0):
            raise ValueError("raw ranking candidate depths are inconsistent")
    if depth is None or depth <= 0:
        raise ValueError("raw ranking payload has no scored candidates")

    models = raw_payload.get("models", {})
    r0_model = models.get("r0", {})
    r1_model = models.get("r1", {})
    timing = raw_payload.get("timing_seconds", {})
    sampling = scope["sampling"]
    return {
        "status": "CONFIRMATION_RERANK_PROVENANCE_FROZEN",
        "protocol": "exp-e45-confirmation-rerank-provenance-v1",
        "created_at_utc": raw_payload.get("created_at_utc"),
        "scope_artifact": raw_payload.get("scope_artifact"),
        "scope_sha256": scope_sha,
        "scope_protocol": scope.get("protocol"),
        "source_file": SOURCE_FILENAME,
        "source_sha256": raw_payload.get("source_sha256"),
        "candidate_sha256": candidate_sha,
        "candidate_sha256_basis": raw_payload.get("candidate_sha256_basis"),
        "raw_rankings_local_path": _relative_or_name(raw_path),
        "raw_rankings_file_sha256": sha256_file(raw_path),
        "r0_selection": raw_payload.get("r0_selection"),
        "r1_selection": raw_payload.get("r1_selection"),
        "methods": {
            "r0": {
                "model": r0_model.get("model"),
                "revision": r0_model.get("revision"),
                "snapshot_modules_sha256": r0_model.get("snapshot_modules_sha256"),
                "score_semantics": r0_model.get("score_semantics"),
                "top_k_chunks": r0_model.get("top_k_chunks"),
                "chunk_chars": r0_model.get("chunk_chars"),
                "chunk_overlap_chars": r0_model.get("chunk_overlap_chars"),
                "batch_size": r0_model.get("batch_size"),
                "heading_prefix": r0_model.get("heading_prefix"),
            },
            "r1": {
                "model": r1_model.get("model"),
                "revision": r1_model.get("revision"),
                "weights_sha256": r1_model.get("weights_sha256"),
                "score_semantics": r1_model.get("score_semantics"),
                "instruction": r1_model.get("instruction"),
                "max_length": r1_model.get("max_length"),
                "batch_size": r1_model.get("batch_size"),
                "dtype": r1_model.get("dtype"),
                "logits_to_keep": r1_model.get("logits_to_keep"),
            },
        },
        "runtime": {
            "device": timing.get("device") or "cuda",
            "bge_embedding_and_ranking_seconds": timing.get(
                "bge_embedding_and_ranking"
            ),
            "qwen3_reranking_seconds": timing.get("qwen3_reranking"),
            "total_local_inference_seconds": timing.get("total_local_inference"),
            "paid_api_calls": raw_payload.get("paid_api_calls"),
        },
        "counts": {
            "candidate_count": len(candidates),
            "ranking_depth_per_arm": depth,
            "dense_score_entries": len(candidates) * depth,
            "reranked_score_entries": len(candidates) * depth,
            "selected_support_group_count": sampling.get("selected_support_group_count"),
            "selected_by_hop": sampling.get("selected_by_hop"),
            "available_eligible_by_hop": sampling.get("available_eligible_by_hop"),
        },
    }


def emit_provenance_from_raw(
    *, scope_path: Path, raw_path: Path, provenance_path: Path
) -> dict[str, Any]:
    scope = validate_scope_file(scope_path)
    raw_payload = json.loads(raw_path.read_text(encoding="utf-8"))
    provenance = build_rerank_provenance(
        scope_path=scope_path,
        raw_path=raw_path,
        raw_payload=raw_payload,
        scope=scope,
    )
    _write_json(provenance_path, provenance)
    return {
        "provenance_output": str(provenance_path),
        "raw_rankings_local_path": provenance["raw_rankings_local_path"],
        "candidate_count": provenance["counts"]["candidate_count"],
        "candidate_sha256": provenance["candidate_sha256"],
    }


def validate_scope_file(scope_path: Path) -> dict[str, Any]:
    scope = json.loads(scope_path.read_text(encoding="utf-8"))
    if scope.get("status") != "SAMPLE_FROZEN_NO_EXECUTION":
        raise ValueError("scope is not frozen")
    ids = scope.get("selected_query_ids")
    if (
        not isinstance(ids, list)
        or len(ids) != scope.get("sample_size_actual")
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("scope has invalid selected ids")
    audit = scope.get("isolation_audit", {})
    required_zero = (
        "direct_exposed_query_overlap",
        "subquestion_id_overlap",
        "support_component_overlap",
        "excluded_overlap",
    )
    if any(audit.get(key) != 0 for key in required_zero):
        raise ValueError("scope isolation audit contains a nonzero overlap")
    return scope


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument(
        "--historical-run",
        type=Path,
        action="append",
        dest="historical_runs",
        help="repeat twice: the frozen 300-question and 200-question run JSONL",
    )
    parser.add_argument(
        "--independent-scope", type=Path, default=DEFAULT_INDEPENDENT_120_SCOPE
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--sample-size", type=int, default=DEFAULT_SAMPLE_SIZE)
    parser.add_argument("--seed", default=DEFAULT_SELECTION_SEED)
    parser.add_argument("--scope", type=Path, help="existing scope JSON for ranking")
    parser.add_argument("--qwen-dir", type=Path, default=DEFAULT_QWEN_DIR)
    parser.add_argument("--hf-cache", type=Path, default=DEFAULT_HF_CACHE)
    parser.add_argument(
        "--raw-rankings",
        type=Path,
        default=DEFAULT_RAW_OUTPUT_DIR / RANKING_ARTIFACT_NAME,
        help="local-only full rankings artifact containing retrieved passage text",
    )
    parser.add_argument("--rank-only", action="store_true")
    parser.add_argument("--scope-only", action="store_true")
    parser.add_argument(
        "--from-raw",
        action="store_true",
        help="emit compact provenance from an existing local raw rankings artifact",
    )
    args = parser.parse_args()

    scope_path = args.scope or args.output_dir / SCOPE_ARTIFACT_NAME
    if not args.rank_only and not args.from_raw:
        historical_runs = tuple(args.historical_runs or DEFAULT_HISTORICAL_500_RUNS)
        scope = build_scope(
            data_dir=args.data_dir,
            historical_runs=historical_runs,
            independent_scope=args.independent_scope,
            sample_size=args.sample_size,
            seed=args.seed,
        )
        _write_json(scope_path, scope)
        print(
            json.dumps(
                {
                    "scope_path": str(scope_path),
                    "selected": scope["sample_size_actual"],
                    "eligible": scope["exclusion"]["eligible_question_count"],
                    "isolation_audit": scope["isolation_audit"],
                    "selected_by_hop": scope["sampling"]["selected_by_hop"],
                },
                ensure_ascii=False,
            )
        )
    if args.scope_only:
        return
    validate_scope_file(scope_path)
    provenance_path = args.output_dir / RANKING_PROVENANCE_NAME
    if args.from_raw:
        summary = emit_provenance_from_raw(
            scope_path=scope_path,
            raw_path=args.raw_rankings,
            provenance_path=provenance_path,
        )
    else:
        summary = build_local_rankings(
            scope_path=scope_path,
            data_dir=args.data_dir,
            qwen_dir=args.qwen_dir,
            output_path=args.raw_rankings,
            provenance_path=provenance_path,
            hf_cache=args.hf_cache,
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
