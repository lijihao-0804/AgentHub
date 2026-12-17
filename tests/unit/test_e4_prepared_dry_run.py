"""E4 offline preparation exercises the real cached consumer path."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from uuid import UUID

from benchmarks.experiments.e4_rag_e2e.prepared_dry_run import ROOT, build_dry_run


def _fixture_rows() -> tuple[list[dict], list[dict]]:
    query_id = "2hop__offline_fixture"
    source_records = []
    rankings = []
    for ordinal in range(5):
        document_id = f"{query_id}::paragraph::{ordinal}"
        opaque_document_id = str(UUID(int=100 + ordinal))
        opaque_chunk_id = str(UUID(int=200 + ordinal))
        snippet = f"Offline source paragraph {ordinal} contains a distinct fact."
        source_records.append(
            {
                "chunk_id": opaque_chunk_id,
                "document_id": opaque_document_id,
                "document_name": f"Source {ordinal}",
                "document_revision_id": str(UUID(int=300 + ordinal)),
                "locator": {"paragraph_ordinal": ordinal, "start": 0, "end": len(snippet)},
                "rerank_score": 1.0 - ordinal,
                "retrieval_score": 0.5,
                "snippet": snippet,
                "source": "cached-fixture",
                "superseded": False,
            }
        )
        rankings.append(
            {
                "chunk_id": f"{document_id}:0",
                "document_id": document_id,
                "rerank_score": 1.0 - ordinal,
            }
        )
    prepared_messages = [
        {"role": "system", "content": "Use supplied evidence."},
        {"role": "user", "content": "What does the source say?"},
        {
            "role": "tool",
            "content": json.dumps({"data": {"results": source_records}}),
        },
    ]
    candidate = {
        "query_id": query_id,
        "arms": {
            "plain_small": {"rerank_ranking": rankings},
            "heading_fill": {"rerank_ranking": rankings},
        },
    }
    prepared = {
        "query_id": query_id,
        "arms": {"structured5": {"messages": prepared_messages}},
    }
    return [candidate], [prepared]


def test_e4_dry_run_rebuilds_raw_sources_without_model_requests() -> None:
    candidate_rows, prepared_rows = _fixture_rows()
    paragraphs = [
        {
            "idx": ordinal,
            "title": f"Source {ordinal}",
            "paragraph_text": f"Offline source paragraph {ordinal} contains a distinct fact.",
        }
        for ordinal in range(5)
    ]
    with tempfile.TemporaryDirectory(dir=ROOT / ".scratch") as scratch:
        raw_source = Path(scratch) / "musique_ans_v1.0_dev.jsonl"
        raw_source.write_text(
            json.dumps(
                {
                    "id": candidate_rows[0]["query_id"],
                    "question": "What does the source say?",
                    "paragraphs": paragraphs,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        summary, rows = asyncio.run(
            build_dry_run(
                candidate_rows=candidate_rows,
                prepared_rows=prepared_rows,
                raw_data_path=raw_source,
            )
        )

    assert summary["status"] == "PREPARED_INTERFACE_ONLY"
    assert summary["raw_source_bytes"] > 0
    assert len(summary["raw_source_sha256"]) == 64
    assert summary["source_match_rate"] == {arm: 1.0 for arm in ("R0", "R1", "R2", "R3", "R4")}
    assert summary["model_requests"] == 0
    assert summary["selector_calls_executed"] == 0
    assert summary["selector_call_plan"] == {"R3": 1, "R4_upper_bound": 1}
    assert summary["generation_config"]["max_tokens"] == 1024
    assert set(rows[0]["arms"]) == {"R0", "R1", "R2", "R3", "R4"}
    assert all(arm["admitted_record_count"] > 0 for arm in rows[0]["arms"].values())
    assert rows[0]["arms"]["R3"]["selector_stub"]["executed"] is False
    assert rows[0]["arms"]["R3"]["selector_stub"]["max_tokens"] == 1024
    assert rows[0]["arms"]["R4"]["selector_stub"]["executed"] is False
    assert rows[0]["arms"]["R2"]["selection_status"] == "MMR_OFFLINE_PREPARED"
    assert rows[0]["arms"]["R2"]["relevance_weight"] == 0.5
    assert rows[0]["arms"]["R2"]["selector_executed"] is True
    assert len(rows[0]["arms"]["R2"]["retriever_input_candidate_ids"]) == 5
    assert len(rows[0]["arms"]["R2"]["retrieved_chunk_ids"]) == 5
    assert len(rows[0]["arms"]["R2"]["admitted_chunk_ids"]) == 5
    assert all(arm["source_coverage_complete"] for arm in rows[0]["arms"].values())

    incomplete_summary, incomplete_rows = asyncio.run(
        build_dry_run(candidate_rows=candidate_rows, prepared_rows=prepared_rows)
    )
    assert incomplete_summary["status"] == "PREPARED_FIXTURE_INCOMPLETE"
    assert incomplete_summary["offline_mmr_cases"] == 0
    assert incomplete_rows[0]["arms"]["R2"]["selection_status"] == "MMR_FIXTURE_INCOMPLETE"
    assert incomplete_rows[0]["arms"]["R2"].get("selector_executed") is None
