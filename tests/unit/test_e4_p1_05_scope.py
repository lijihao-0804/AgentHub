"""Offline tests for P1-05 confirmation isolation and sampling."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from benchmarks.experiments.e4_rag_e2e import p1_05_scope
from benchmarks.experiments.e4_rag_e2e.p1_05_scope import (
    allocate_stratified_quotas,
    analyze_exclusions,
    build_scope,
    question_subquestion_ids,
    select_confirmation,
    support_components,
)


def _record(
    query_id: str,
    *,
    sub_ids: list[int] | None = None,
    supporting_texts: list[str] | None = None,
    answer: str = "GOLD_SECRET",
) -> dict:
    parts = query_id.split("__", 1)[1].split("_") if "__" in query_id else []
    decomposition_ids = sub_ids if sub_ids is not None else [int(part) for part in parts]
    texts = supporting_texts or [f"support text for {query_id}"]
    paragraphs = [
        {
            "idx": index,
            "title": f"title {index}",
            "paragraph_text": text,
            "is_supporting": True,
        }
        for index, text in enumerate(texts)
    ]
    return {
        "id": query_id,
        "question": f"question {query_id}",
        "question_decomposition": [
            {"id": sub_id, "question": f"subquestion {sub_id}", "answer": answer}
            for sub_id in decomposition_ids
        ],
        "paragraphs": paragraphs,
        "answer": answer,
        "answer_aliases": [answer],
        "answerable": True,
    }


def _profile_records(count: int, start: int = 10000, hops: int = 2) -> list[dict]:
    records = []
    next_id = start
    for _index in range(count):
        sub_ids = list(range(next_id, next_id + hops))
        next_id += hops
        query_id = f"{hops}hop__" + "_".join(str(sub_id) for sub_id in sub_ids)
        records.append(_record(query_id, sub_ids=sub_ids))
    return records


def test_exclusion_covers_subquestions_and_transitive_support_groups() -> None:
    exposed = _record(
        "2hop__1_2",
        sub_ids=[1, 2],
        supporting_texts=["Shared  Support", "unique exposed"],
        answer="SECRET_EXPOSED",
    )
    connected = _record(
        "2hop__3_4",
        sub_ids=[3, 4],
        supporting_texts=["shared support", "linked second"],
        answer="SECRET_CONNECTED",
    )
    transitive = _record(
        "3hop__5_6_7",
        sub_ids=[5, 6, 7],
        supporting_texts=["linked second", "unique tail"],
        answer="SECRET_TRANSITIVE",
    )
    shared_subquestion = _record(
        "2hop__1_8",
        sub_ids=[1, 8],
        supporting_texts=["independent support"],
        answer="SECRET_SUBQUESTION",
    )
    eligible = _record(
        "2hop__9_10",
        sub_ids=[9, 10],
        supporting_texts=["fresh support"],
        answer="SECRET_ELIGIBLE",
    )
    records = [exposed, connected, transitive, shared_subquestion, eligible]

    components = support_components(records)
    assert ["2hop__1_2", "2hop__3_4", "3hop__5_6_7"] in components
    analysis = analyze_exclusions(records, {exposed["id"]})

    assert [row["id"] for row in analysis["eligible_records"]] == ["2hop__9_10"]
    assert analysis["excluded_ids"] == {
        "2hop__1_2",
        "2hop__3_4",
        "3hop__5_6_7",
        "2hop__1_8",
    }
    assert analysis["metrics"]["exposed_subquestion_ids_count"] == 2
    assert analysis["metrics"]["support_component_member_count"] == 3
    assert analysis["metrics"]["subquestion_match_count"] == 2


def test_question_subquestion_ids_reject_malformed_ids() -> None:
    with pytest.raises(ValueError, match="invalid MuSiQue question id"):
        question_subquestion_ids(_record("bad-id", sub_ids=[1]))


def test_stratified_quotas_include_every_nonempty_eligible_hop() -> None:
    quotas = allocate_stratified_quotas({2: 377, 3: 3, 4: 0}, 100)
    assert quotas == {2: 99, 3: 1}

    eligible = _profile_records(7, start=100, hops=2) + _profile_records(
        2, start=200, hops=3
    )
    first, by_hop, available = select_confirmation(
        eligible, sample_size=5, seed="fixed-seed"
    )
    second, _, _ = select_confirmation(eligible, sample_size=5, seed="fixed-seed")
    assert [record["id"] for record in first] == [record["id"] for record in second]
    assert len(first) == 5
    assert by_hop == {"2": 4, "3": 1}
    assert available == {"2": 7, "3": 2}


def test_seed_changes_selection_with_fixed_stratum_quotas() -> None:
    eligible = _profile_records(60, start=1000, hops=2) + _profile_records(
        2, start=9000, hops=3
    )
    first, first_by_hop, _ = select_confirmation(
        eligible, sample_size=20, seed="seed-a"
    )
    second, second_by_hop, _ = select_confirmation(
        eligible, sample_size=20, seed="seed-b"
    )
    assert first_by_hop == second_by_hop == {"2": 19, "3": 1}
    assert {row["id"] for row in first} != {row["id"] for row in second}
    assert {row["id"] for row in first} <= {row["id"] for row in eligible}


def test_build_scope_freezes_100_and_exposes_no_gold_answers(tmp_path: Path) -> None:
    historical = _profile_records(500, start=1, hops=2)
    independent = _profile_records(120, start=50000, hops=2)
    eligible_2hop = _profile_records(120, start=100000, hops=2)
    eligible_3hop = _profile_records(5, start=200000, hops=3)
    all_records = historical + independent + eligible_2hop + eligible_3hop

    data_dir = tmp_path / "source"
    data_dir.mkdir()
    source_path = data_dir / p1_05_scope.SOURCE_FILENAME
    source_path.write_text(
        "\n".join(json.dumps(row) for row in all_records) + "\n", encoding="utf-8"
    )
    first_run = tmp_path / "historical-300.jsonl"
    second_run = tmp_path / "historical-200.jsonl"
    first_run.write_text(
        "\n".join(
            json.dumps({"query_id": row["id"]}) for row in historical[:300]
        )
        + "\n",
        encoding="utf-8",
    )
    second_run.write_text(
        "\n".join(
            json.dumps({"query_id": row["id"]}) for row in historical[300:]
        )
        + "\n",
        encoding="utf-8",
    )
    historical_paths = [first_run, second_run]
    independent_scope_path = tmp_path / "independent.json"
    independent_scope_path.write_text(
        json.dumps(
            {
                "status": "SAMPLE_FROZEN_NO_EXECUTION",
                "selected_query_ids": [row["id"] for row in independent],
            }
        ),
        encoding="utf-8",
    )

    actual_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    previous_sha = p1_05_scope.SOURCE_SHA256
    p1_05_scope.SOURCE_SHA256 = actual_sha
    try:
        scope = build_scope(
            data_dir=data_dir,
            historical_runs=historical_paths,
            independent_scope=independent_scope_path,
            sample_size=100,
            seed="unit-seed",
        )
    finally:
        p1_05_scope.SOURCE_SHA256 = previous_sha

    assert scope["sample_size_actual"] == 100
    assert scope["exclusion"]["exposed_query_ids_count"] == 620
    assert scope["exclusion"]["eligible_question_count"] == 125
    assert scope["sampling"]["selected_by_hop"] == {"2": 96, "3": 4}
    assert scope["isolation_audit"]["support_component_overlap"] == 0
    assert scope["isolation_audit"]["gold_answers_used_for_ranking_or_selection"] is False
    serialized = json.dumps(scope, ensure_ascii=False)
    assert "GOLD_SECRET" not in serialized
    assert "answer" not in scope["isolation_audit"]



def test_compact_rerank_provenance_omits_query_and_passage_text(tmp_path: Path) -> None:
    scope_path = tmp_path / "scope.json"
    scope = {
        "status": "SAMPLE_FROZEN_NO_EXECUTION",
        "protocol": p1_05_scope.SCOPE_PROTOCOL,
        "sample_size_actual": 2,
        "selected_query_ids": ["2hop__1_2", "2hop__3_4"],
        "sampling": {
            "selected_support_group_count": 2,
            "selected_by_hop": {"2": 2},
            "available_eligible_by_hop": {"2": 2},
        },
        "isolation_audit": {
            "direct_exposed_query_overlap": 0,
            "subquestion_id_overlap": 0,
            "support_component_overlap": 0,
            "excluded_overlap": 0,
        },
    }
    scope_path.write_text(json.dumps(scope), encoding="utf-8")
    candidates = [
        {
            "query_id": query_id,
            "case_id": query_id,
            "group_id": query_id,
            "arms": {
                "plain_small": {
                    "rerank_ranking": [
                        {"chunk_id": f"{query_id}::chunk::0", "rerank_score": 0.5}
                    ]
                },
                "qwen3_rerank": {
                    "rerank_ranking": [
                        {"chunk_id": f"{query_id}::chunk::0", "rerank_score": 3.0}
                    ]
                },
            },
        }
        for query_id in scope["selected_query_ids"]
    ]
    raw = {
        "created_at_utc": "2026-12-18T00:00:00+00:00",
        "scope_artifact": "scope.json",
        "scope_sha256": p1_05_scope.sha256_file(scope_path),
        "source_sha256": p1_05_scope.SOURCE_SHA256,
        "candidate_sha256": p1_05_scope.canonical_sha256(candidates),
        "candidate_sha256_basis": "canonical",
        "candidate_count": 2,
        "r0_selection": "bge_dense_only",
        "r1_selection": "qwen3_rerank",
        "models": {
            "r0": {
                "model": "BAAI/bge-m3",
                "revision": "rev-bge",
                "snapshot_modules_sha256": "module-sha",
                "score_semantics": "dense",
                "top_k_chunks": 1,
                "chunk_chars": 900,
                "chunk_overlap_chars": 150,
                "batch_size": 8,
                "heading_prefix": False,
            },
            "r1": {
                "model": "Qwen/Qwen3-Reranker-0.6B",
                "revision": "rev-qwen",
                "weights_sha256": "qwen-sha",
                "score_semantics": "logit difference",
                "instruction": "rank",
                "max_length": 8192,
                "batch_size": 4,
                "dtype": "float16",
                "logits_to_keep": 1,
            },
        },
        "timing_seconds": {
            "device": "cuda",
            "bge_embedding_and_ranking": 1.0,
            "qwen3_reranking": 2.0,
            "total_local_inference": 3.0,
        },
        "paid_api_calls": 0,
        "candidates": candidates,
    }
    raw_path = tmp_path / "rankings.json"
    raw_path.write_text(json.dumps(raw), encoding="utf-8")

    provenance = p1_05_scope.build_rerank_provenance(
        scope_path=scope_path,
        raw_path=raw_path,
        raw_payload=raw,
        scope=scope,
    )
    serialized = json.dumps(provenance, ensure_ascii=False)
    assert provenance["counts"]["candidate_count"] == 2
    assert provenance["counts"]["reranked_score_entries"] == 2
    assert provenance["counts"]["selected_support_group_count"] == 2
    assert provenance["counts"]["selected_by_hop"] == {"2": 2}
    assert provenance["methods"]["r1"]["weights_sha256"] == "qwen-sha"
    assert provenance["raw_rankings_local_path"].endswith("rankings.json")
    assert "query_id" not in serialized
    assert "chunk_id" not in serialized
    assert "candidates" not in provenance
