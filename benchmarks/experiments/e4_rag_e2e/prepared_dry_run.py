"""Prepare E4 R0-R4 messages through the cached consumer path without model calls.

This is an interface dry-run, not a selector or answer-quality evaluation. The
frozen candidate cache provides 20 ranked candidates per question, while the
prepared artifact retains source text only for the structured5 consumer result.
Candidate/source intersections are therefore recorded explicitly per arm.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from benchmarks.experiments.e4_rag_e2e.mmr import R2_RELEVANCE_WEIGHT, mmr_top_k
from benchmarks.experiments.e4_rag_e2e.protocol import GENERATION_CONFIG, SELECTOR_CONFIG
from benchmarks.public_rag.consumer_replay import (
    CONTEXT,
    CachedConsumerRetriever,
    _Session,
    admit_result,
    definition,
    recover_records,
    search_knowledge,
)
from benchmarks.public_rag.scenario_runner import chunks
from packages.tools.contracts import ToolExecutionContext

ROOT = Path(__file__).resolve().parents[3]
CANDIDATES = (
    ROOT
    / "benchmarks/public_rag/results/consumer-rag-20261023"
    / "confirmation-candidates-1/run.jsonl"
)
CANDIDATE_META = CANDIDATES.with_name("meta.json")
PREPARED = (
    ROOT
    / "benchmarks/public_rag/results/consumer-rag-20261023"
    / "confirmation-prepared-1/prepared.jsonl"
)

# The configured answer and selector contracts are recorded, never dispatched.
ARM_NAMES = ("R0", "R1", "R2", "R3", "R4")
OUTPUT_SCHEMA_VERSION = 1


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _tool_payload(messages: list[dict[str, Any]]) -> dict[str, Any]:
    for message in messages:
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if isinstance(content, str):
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                return parsed
    raise ValueError("prepared structured5 tool payload is unavailable")


def _source_records(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    payload = _tool_payload(messages)
    data = payload.get("data", payload)
    rows = data.get("results", []) if isinstance(data, dict) else []
    return [
        row
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("snippet"), str)
        and isinstance(row.get("locator"), dict)
        and isinstance(row.get("chunk_id"), str)
    ]


def _cached_rankings(candidate: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {
        "R0": candidate["arms"]["plain_small"]["rerank_ranking"],
        "R1": candidate["arms"]["heading_fill"]["rerank_ranking"],
        "R2": candidate["arms"]["heading_fill"]["rerank_ranking"],
        "R3": candidate["arms"]["heading_fill"]["rerank_ranking"],
        "R4": candidate["arms"]["heading_fill"]["rerank_ranking"],
    }


def _raw_source_index(
    path: Path,
    *,
    query_ids: set[str],
    chunk_chars: int,
    overlap_chars: int,
) -> tuple[dict[str, dict[str, Any]], str, int]:
    digest = hashlib.sha256()
    size = 0
    source: dict[str, dict[str, Any]] = {}
    with path.open("rb") as raw_file:
        for line in raw_file:
            size += len(line)
            digest.update(line)
            record = json.loads(line)
            query_id = record.get("id")
            if query_id not in query_ids:
                continue
            if query_id in source:
                raise ValueError(f"duplicate raw MuSiQue query id: {query_id}")
            paragraphs = record.get("paragraphs")
            if not isinstance(paragraphs, list):
                raise ValueError(f"raw MuSiQue paragraphs missing for {query_id}")
            units = []
            for paragraph in paragraphs:
                ordinal = paragraph.get("idx")
                title = paragraph.get("title")
                text = paragraph.get("paragraph_text")
                if (
                    type(ordinal) is not int
                    or not isinstance(title, str)
                    or not isinstance(text, str)
                ):
                    raise ValueError(f"invalid raw MuSiQue source paragraph for {query_id}")
                units.append(
                    {
                        "document_id": f"{query_id}::paragraph::{ordinal}",
                        "case_id": query_id,
                        "title": title,
                        "section": "",
                        "text": text,
                        "ordinal": ordinal,
                    }
                )
            source[query_id] = {
                "question": record.get("question"),
                "units": units,
                "chunks": chunks(units, True, chunk_chars, overlap_chars),
            }
    missing = query_ids - source.keys()
    if missing:
        raise ValueError(f"raw MuSiQue source is missing {len(missing)} cached query ids")
    return source, digest.hexdigest(), size


def _recover_ranked_source(
    rankings: list[dict[str, Any]],
    source_records: list[dict[str, Any]],
    *,
    raw_chunks: dict[str, dict[str, Any]] | None = None,
    raw_units: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if raw_chunks is not None:
        by_document = {unit["document_id"]: unit for unit in raw_units or []}
        ranked = []
        for candidate in rankings:
            source = raw_chunks.get(candidate["chunk_id"])
            if source is None:
                continue
            ranked.append({**source, "rerank_score": float(candidate["rerank_score"])})
        return ranked, list(by_document.values())

    by_source_position = {
        (
            int(record["locator"].get("paragraph_ordinal", -1)),
            int(record["locator"].get("start", 0)),
        ): record
        for record in source_records
    }
    units_by_document: dict[str, dict[str, Any]] = {}
    ranked: list[dict[str, Any]] = []
    for candidate in rankings:
        try:
            ordinal = int(candidate["document_id"].rsplit("::paragraph::", 1)[1])
            start = int(candidate["chunk_id"].rsplit(":", 1)[1])
        except (KeyError, ValueError, IndexError):
            continue
        source = by_source_position.get((ordinal, start))
        if source is None:
            continue
        document_id = source["document_id"]
        units_by_document[document_id] = {
            "document_id": document_id,
            "title": source.get("document_name", ""),
            "text": source["snippet"],
            "ordinal": ordinal,
        }
        ranked.append(
            {
                "chunk_id": source["chunk_id"],
                "document_id": document_id,
                "body": source["snippet"],
                "start": int(source["locator"].get("start", 0)),
                "end": int(source["locator"].get("end", len(source["snippet"]))),
                "rerank_score": float(candidate["rerank_score"]),
            }
        )
    return ranked, list(units_by_document.values())


async def _prepare_arm(
    *, query: str, ranked: list[dict[str, Any]], units: list[dict[str, Any]]
) -> dict[str, Any]:
    retriever = CachedConsumerRetriever(ranked, units)
    tool_definition = definition()
    execution_context = ToolExecutionContext(CONTEXT, UUID(int=9), "consumer-retrieval")
    payload = await search_knowledge(
        execution_context,
        tool_definition,
        {"query": query, "limit": 5},
        _Session,
        retriever=retriever,
    )
    observation, admitted, messages, budget = await admit_result(
        query,
        payload,
        tool_definition,
        limit=5,
        model=GENERATION_CONFIG["model"],
        max_output_tokens=GENERATION_CONFIG["max_tokens"],
    )
    return {
        "messages": messages,
        "retrieved_records": len(retriever.last.evidence),
        "retrieved_chunk_ids": [item.chunk_id for item in retriever.last.evidence],
        "admitted_record_count": len(recover_records(admitted)),
        "admitted_chunk_ids": [
            item["chunk_id"]
            for item in recover_records(admitted)
            if isinstance(item.get("chunk_id"), str)
        ],
        "budget": budget,
        "observation_present": observation is not None,
    }


async def build_dry_run(
    *,
    candidate_rows: list[dict[str, Any]],
    prepared_rows: list[dict[str, Any]],
    raw_data_path: Path | None = None,
    chunk_chars: int = 900,
    overlap_chars: int = 150,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    candidates = {row["query_id"]: row for row in candidate_rows}
    prepared = {row["query_id"]: row for row in prepared_rows}
    if len(candidates) != len(candidate_rows) or len(prepared) != len(prepared_rows):
        raise ValueError("duplicate query_id in frozen E4 inputs")
    if candidates.keys() != prepared.keys():
        raise ValueError("candidate and prepared query sets differ")

    raw_sources: dict[str, dict[str, Any]] = {}
    raw_digest = None
    raw_size = None
    if raw_data_path is not None:
        raw_sources, raw_digest, raw_size = _raw_source_index(
            raw_data_path,
            query_ids=set(candidates),
            chunk_chars=chunk_chars,
            overlap_chars=overlap_chars,
        )

    output_rows: list[dict[str, Any]] = []
    per_arm_counts = {
        arm: {"prepared": 0, "cached_ranked_candidates": 0, "matched_source_candidates": 0}
        for arm in ARM_NAMES
    }
    for query_id in sorted(candidates):
        candidate = candidates[query_id]
        prepared_case = prepared[query_id]
        source_records = _source_records(prepared_case["arms"]["structured5"]["messages"])
        messages = prepared_case["arms"]["structured5"]["messages"]
        query_messages = [m for m in messages if m.get("role") == "user"]
        if not query_messages or not isinstance(query_messages[-1].get("content"), str):
            raise ValueError(f"prepared user query missing for {query_id}")
        query = query_messages[-1]["content"]
        raw_case = raw_sources.get(query_id)
        if raw_case is not None and raw_case["question"] != query:
            raise ValueError(f"raw MuSiQue question differs from prepared query {query_id}")
        arm_rows: dict[str, Any] = {}
        for arm, ranking in _cached_rankings(candidate).items():
            raw_chunks = (
                {chunk["chunk_id"]: chunk for chunk in raw_case["chunks"]}
                if raw_case is not None
                else None
            )
            ranked, units = _recover_ranked_source(
                ranking,
                source_records,
                raw_chunks=raw_chunks,
                raw_units=raw_case["units"] if raw_case is not None else None,
            )
            if raw_case is not None and len(ranked) != len(ranking):
                raise ValueError(
                    f"raw source matched {len(ranked)} of {len(ranking)} candidates "
                    f"for {query_id}/{arm}"
                )
            selected = ranked
            if arm == "R2" and raw_case is not None:
                selected = list(
                    mmr_top_k(
                        ranked,
                        relevance_weight=R2_RELEVANCE_WEIGHT,
                        top_k=5,
                    )
                )
            prepared_arm = await _prepare_arm(query=query, ranked=selected, units=units)
            prepared_arm.update(
                {
                    "cached_ranked_candidates": len(ranking),
                    "recovered_source_candidates": len(ranked),
                    "source_coverage_complete": len(ranked) == len(ranking),
                    "retriever_input_candidate_ids": [row["chunk_id"] for row in selected],
                }
            )
            if arm == "R2":
                if raw_case is None:
                    prepared_arm["selection_status"] = "MMR_FIXTURE_INCOMPLETE"
                else:
                    prepared_arm["selection_status"] = "MMR_OFFLINE_PREPARED"
                    prepared_arm["relevance_weight"] = R2_RELEVANCE_WEIGHT
                    prepared_arm["selector_executed"] = True
            elif arm == "R3":
                prepared_arm["selector_stub"] = {
                    "executed": False,
                    "selection": "pass_through_cached_ranking",
                    "planned_calls": 1,
                    **SELECTOR_CONFIG,
                }
            elif arm == "R4":
                prepared_arm["selector_stub"] = {
                    "executed": False,
                    "selection": "pass_through_cached_ranking",
                    "planned_calls_upper_bound": 1,
                    "reason": "adaptive thresholds and query_entity_coverage are unavailable",
                    **SELECTOR_CONFIG,
                }
            else:
                prepared_arm["selection_status"] = "CACHED_ORDER_ONLY"
            arm_rows[arm] = prepared_arm
            per_arm_counts[arm]["prepared"] += 1
            per_arm_counts[arm]["cached_ranked_candidates"] += len(ranking)
            per_arm_counts[arm]["matched_source_candidates"] += len(ranked)
        output_rows.append({"query_id": query_id, "arms": arm_rows})

    summary = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "experiment": "E4 R0-R4 prepared dry-run",
        "status": (
            "PREPARED_INTERFACE_ONLY"
            if raw_data_path is not None
            else "PREPARED_FIXTURE_INCOMPLETE"
        ),
        "candidate_source": str(CANDIDATES.relative_to(ROOT)),
        "prepared_source": str(PREPARED.relative_to(ROOT)),
        "raw_source": str(raw_data_path.resolve()) if raw_data_path is not None else None,
        "raw_source_bytes": raw_size,
        "raw_source_sha256": raw_digest,
        "source_match_rate": {
            arm: round(
                per_arm_counts[arm]["matched_source_candidates"]
                / per_arm_counts[arm]["cached_ranked_candidates"],
                6,
            )
            if per_arm_counts[arm]["cached_ranked_candidates"]
            else 0.0
            for arm in ARM_NAMES
        },
        "cases": len(output_rows),
        "arms": per_arm_counts,
        "model_requests": 0,
        "answer_quality_scored": False,
        "generation_config_reference": "GENERATION_CONFIG",
        "generation_config": dict(GENERATION_CONFIG),
        "selector_calls_executed": 0,
        "offline_mmr_cases": len(output_rows) if raw_data_path is not None else 0,
        "r2_relevance_weight": R2_RELEVANCE_WEIGHT,
        "selector_call_plan": {
            "R3": len(output_rows),
            "R4_upper_bound": len(output_rows),
        },
        "limitations": [
            "without --raw-data, source text is limited to structured5 evidence "
            "and R2 MMR is skipped",
            "R3/R4 stubs pass through cached order without complementary selection",
            "R4 thresholds and query_entity_coverage are unavailable",
            "no model generation, selector execution, or answer-quality scoring occurred",
        ],
    }
    return summary, output_rows


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--raw-data", type=Path)
    args = parser.parse_args()
    if args.output_dir.exists():
        raise ValueError("refusing to overwrite E4 dry-run output")
    chunk_chars, overlap_chars = 900, 150
    if CANDIDATE_META.exists():
        meta = json.loads(CANDIDATE_META.read_text(encoding="utf-8"))
        config = meta["protocol"]["musique"]
        chunk_chars = int(config["chunk_chars"])
        overlap_chars = int(config["overlap_chars"])
    summary, rows = await build_dry_run(
        candidate_rows=_read_jsonl(CANDIDATES),
        prepared_rows=_read_jsonl(PREPARED),
        raw_data_path=args.raw_data,
        chunk_chars=chunk_chars,
        overlap_chars=overlap_chars,
    )
    args.output_dir.mkdir(parents=True)
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (args.output_dir / "prepared.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
