import asyncio
import json
from pathlib import Path

import httpx
import pytest

from benchmarks.experiments.e4_rag_e2e.highhop import frozen_context as frozen
from benchmarks.experiments.e4_rag_e2e.highhop.paid_runner import (
    VARIANT_CONFIG,
    run_integrated,
    scope_cases,
)

ROOT = Path(__file__).resolve().parents[2]


def source_record():
    return {
        "query_id": "q1",
        "hop": 3,
        "support_group": "g1",
        "question": "Q?",
        "answers": ["A"],
        "arms": {
            arm: [
                {"chunk_id": f"{arm}-1", "body": f"Body for {arm}"},
                {"chunk_id": f"{arm}-2", "body": "Second body"},
            ]
            for arm in frozen.ARMS
        },
    }


def package():
    variants = {
        "R6b_base": {"instruction": "Answer.", "enable_thinking": False, "max_tokens": 1024},
        "R6b_cot": {
            "instruction": "Reason then answer.",
            "enable_thinking": False,
            "max_tokens": 1536,
        },
        "R6b_think": {"instruction": "Answer.", "enable_thinking": True, "max_tokens": 1536},
    }
    rows = [source_record() | {"query_id": f"q{i}"} for i in range(10)]
    return frozen.make_package(
        rows,
        source_scope_sha256="a" * 64,
        model="qwen-test",
        variants=variants,
        pilot_query_ids=[f"q{i}" for i in range(10)],
    )


def test_integrated_offline_five_matrix_and_evidence_coverage(tmp_path):
    scope_path, train_path = tmp_path / "scope.json", tmp_path / "train.jsonl"
    cases, sources = [], []
    for qid, hop, support_index, answer in (("q3", 3, 0, "Paris"), ("q4", 4, 2, "Rome")):
        cases.append({"id": qid, "hops": hop, "group_id": f"group-{qid}"})
        sources.append(
            {
                "id": qid,
                "question": f"What is answer for {qid}?",
                "answer": answer,
                "answer_aliases": [],
                "question_decomposition": [f"hop {i}" for i in range(hop)],
                "paragraphs": [
                    {
                        "idx": i,
                        "title": f"Doc {i}",
                        "paragraph_text": f"Fact {i} for {qid}.",
                        "is_supporting": i == support_index,
                    }
                    for i in range(4)
                ],
            }
        )
    scope_path.write_text(
        json.dumps({"status": "READY", "selected_cases": cases}), encoding="utf-8"
    )
    train_path.write_text("\n".join(json.dumps(row) for row in sources) + "\n", encoding="utf-8")
    scope, records = scope_cases(scope_path, train_path)

    class Engine:
        def encode(self, chunks):
            return chunks

        def recall(self, question, chunks, vectors):
            return chunks

        def rerank(self, question, chunks):
            return [
                dict(chunk, rerank_score=float(len(chunks) - i)) for i, chunk in enumerate(chunks)
            ]

    hosts, payloads = [], []

    def handler(request):
        payload = json.loads(request.content)
        hosts.append(request.url.host)
        payloads.append(payload)
        system = payload["messages"][0]["content"].casefold()
        user = payload["messages"][-1]["content"].casefold()
        if payload["max_tokens"] == 256 and "decompose" in system:
            content = '["find first", "find second"]'
        elif "select up to five complementary passages" in system:
            content = '{"ids":[0]}'
        elif payload["max_tokens"] == 256:
            content = '{"query":"fact"}'
        else:
            answer = "Paris" if "q3" in user else "Rome"
            result = {"answer": answer, "unanswerable": False, "cited_chunk_ids": []}
            if "evidence_chain" in system:
                result["evidence_chain"] = ["Mock passage supports answer"]
            content = json.dumps(result)
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [
                    {
                        "message": {
                            "content": content,
                            **(
                                {"reasoning_content": "mock private reasoning"}
                                if payload.get("enable_thinking")
                                else {}
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12},
            },
        )

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://mock.invalid/v1/"
        ) as client:
            return await run_integrated(
                scope=scope,
                records=records,
                work_dir=tmp_path / "run",
                client=client,
                engine=Engine(),
                dispatch_live=True,
            )

    summary = asyncio.run(go())
    assert summary["status"] == "INCOMPLETE"
    assert set(hosts) == {"mock.invalid"}
    assert len(payloads) == 8 * len(records)
    scores = [
        json.loads(line) for line in (tmp_path / "run" / "scores.jsonl").read_text().splitlines()
    ]
    assert len(scores) == 5 * len(records)
    assert {row["variant"] for row in scores} == set(VARIANT_CONFIG)
    by_key = {(row["query_id"], row["variant"]): row for row in scores}
    assert by_key[("q3", "R6b_base")]["answer_em"] == 1
    assert by_key[("q4", "R6b_base")]["answer_em"] == 1
    assert by_key[("q4", "R1_base")]["visible_evidence_recall"] == 1
    assert by_key[("q4", "R3_base")]["visible_evidence_recall"] == 0
    assert by_key[("q4", "R6b_base")]["visible_evidence_recall"] == 0
    raw_rows = [
        json.loads(line)
        for line in (tmp_path / "run" / "raw_outputs.jsonl").read_text().splitlines()
    ]
    q4_r6b_hashes = {
        row["context_sha256"] for row in raw_rows if row["query_id"] == "q4" and row["arm"] == "R6b"
    }
    assert len(q4_r6b_hashes) == 1
    e47_scores = [
        json.loads(line)
        for line in (tmp_path / "run" / "e47-scores.jsonl").read_text().splitlines()
    ]
    assert len(e47_scores) == 0
    assert (tmp_path / "run" / "master-ledger.jsonl").exists()
    ledger = [
        json.loads(line)
        for line in (tmp_path / "run" / "master-ledger.jsonl").read_text().splitlines()
    ]
    assert any("/R6b/R6b_think" in row.get("logical_key", "") for row in ledger)
    assert summary["master_usage"]["physical_attempts_settled"] == len(payloads)
    captures = [
        json.loads(line)
        for line in (tmp_path / "run" / "e47-contexts.jsonl").read_text().splitlines()
    ]
    assert all(row["selected_passages"] and row["final_prompt_context_hash"] for row in captures)
    assert all(row["context_preparation_ms"] >= 0 for row in captures)


def test_three_answer_variants_share_exact_ordered_r6b_context():
    artifact = package()
    row = artifact["records"][0]
    frozen.validate_package(artifact)
    expected = row["arms"]["R6b"]["context_sha256"]
    assert {v["r6b_context_sha256"] for v in row["r6b_variants"].values()} == {expected}
    assert [
        p["chunk_id"]
        for p in json.loads(row["r6b_variants"]["R6b_think"]["messages"][1]["content"])["passages"]
    ] == row["arms"]["R6b"]["ordered_passage_ids"]


def test_context_tamper_is_detected():
    artifact = package()
    artifact["records"][0]["r6b_variants"]["R6b_base"]["messages"][1]["content"] += " "
    with pytest.raises(ValueError, match="message hash"):
        frozen.validate_package(artifact)


def test_run_requires_highhop_pilot_scope():
    artifact = package()
    frozen.validate_package(artifact)
    artifact["pilot_query_ids"] = artifact["pilot_query_ids"][:-1]
    with pytest.raises(ValueError, match="exactly 10 pilot"):
        frozen.validate_package(artifact)
