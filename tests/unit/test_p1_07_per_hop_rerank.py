import asyncio
import json
from decimal import Decimal

import httpx
import pytest

from benchmarks.experiments.e4_rag_e2e import p1_07_per_hop_rerank as experiment


def test_decomposition_requires_strict_two_to_four_unique_nonempty_strings():
    questions, fallback = experiment.parse_subquestions(
        '["Who founded the club?", "When was it founded?"]', "Original question"
    )
    assert questions == ["Who founded the club?", "When was it founded?"]
    assert fallback is False
    for malformed in (
        "not-json",
        "{}",
        "[]",
        '["one"]',
        '["one", "one"]',
        '["one", 2]',
        '[" ", "two"]',
        '["a", "b", "c", "d", "e"]',
    ):
        assert experiment.parse_subquestions(malformed, "Original question") == (
            ["Original question"],
            True,
        )


def test_per_hop_reranking_uses_identical_pool_and_round_robin_quota():
    pool = [
        {"chunk_id": f"c{index}", "document_id": f"d{index}", "body": f"passage {index}"}
        for index in range(6)
    ]

    class Engine:
        def __init__(self):
            self.seen = []

        def rerank(self, query, candidates):
            self.seen.append((query, [row["chunk_id"] for row in candidates]))
            order = list(reversed(candidates)) if query == "second" else candidates
            return [dict(row, rerank_score=len(order) - index) for index, row in enumerate(order)]

    engine = Engine()
    selected = experiment.per_hop_fusion(engine, ["first", "second"], pool, limit=5)
    assert [row["chunk_id"] for row in selected] == ["c0", "c5", "c1", "c4", "c2"]
    assert all(candidate_ids == [f"c{i}" for i in range(6)] for _, candidate_ids in engine.seen)
    assert [row["supporting_subquestion_index"] for row in selected] == [0, 1, 0, 1, 0]


def test_per_hop_rejects_reranker_that_changes_candidate_membership():
    class BadEngine:
        def rerank(self, query, candidates):
            return candidates[:-1]

    with pytest.raises(ValueError, match="changed candidate membership"):
        experiment.per_hop_fusion(
            BadEngine(),
            ["first", "second"],
            [{"chunk_id": "a"}, {"chunk_id": "b"}],
        )


def test_two_hop_quota_refills_unique_candidates_to_both_requested_limits():
    first = ["a", "b", "c", "d", "e", "f", "k", "l", "m"]
    second = ["b", "a", "g", "h", "i", "j", "n", "o", "p"]

    def ranked(ids):
        return [{"chunk_id": value, "document_id": value} for value in ids]

    per_hop = [ranked(first), ranked(second)]
    r6a = experiment.round_robin_fusion(per_hop, per_hop_quota=2, limit=5)
    r6b = experiment.round_robin_fusion(per_hop, per_hop_quota=3, limit=12)
    assert [row["chunk_id"] for row in r6a] == ["a", "b", "c", "g", "d"]
    assert [row["chunk_id"] for row in r6b] == [
        "a",
        "b",
        "c",
        "g",
        "d",
        "h",
        "e",
        "i",
        "f",
        "j",
        "k",
        "n",
    ]


def test_invalid_split_fallback_refills_from_original_ranked_pool():
    original_pool = [
        {"chunk_id": f"chunk-{index}", "document_id": f"doc-{index}"} for index in range(15)
    ]
    subquestions, fallback = experiment.parse_subquestions("bad json", "Original")
    assert fallback is True
    assert subquestions == ["Original"]
    fused = experiment.round_robin_fusion([original_pool], per_hop_quota=2, limit=12)
    assert [row["chunk_id"] for row in fused] == [f"chunk-{index}" for index in range(12)]


def test_historical_baseline_rows_must_cover_exact_query_arm_pairs(tmp_path):
    path = tmp_path / "scores.json"
    rows = [{"query_id": query, "arm": arm} for query in ("q1", "q2") for arm in ("R1", "R3", "R5")]
    path.write_text(json.dumps({"rows": rows}), encoding="utf-8")
    assert len(experiment.load_historical_baselines(path, ["q1", "q2"])) == 6
    with pytest.raises(ValueError, match="cover the frozen diagnostic IDs exactly"):
        experiment.load_historical_baselines(path, ["q1", "q2", "q3"])


def test_rewrite_receipt_loader_keeps_raw_reply_out_of_export_shape(tmp_path):
    path = tmp_path / "private-ledger.jsonl"
    logical = "run/historical_diagnosis/q1/R5/rewrite"
    receipt = {
        "event": "settle",
        "key": logical + "#attempt=0",
        "logical_key": logical,
        "served_model": "deepseek-v4.1-flash-1214",
        "finish_reason": "stop",
        "content": '{"query":"Find the bridge entity"}',
        "input_tokens": 40,
        "output_tokens": 8,
        "latency_ms": 120,
        "cost_cny": "0.000144",
    }
    path.write_text(json.dumps(receipt) + "\n", encoding="utf-8")
    loaded = experiment.load_saved_r5_rewrite_receipts(
        path,
        cohort="historical_diagnosis",
        query_ids=["q1"],
        expected_model="deepseek-v4.1-flash-1214",
    )
    assert loaded["q1"]["query"] == "Find the bridge entity"
    assert "content" not in loaded["q1"]
    assert loaded["q1"]["receipt_provenance"]["receipt_sha256"]


def test_summary_reports_group_bootstrap_and_cost_delta_with_shared_rows():
    rows = []
    for query, group, arm, f1, cost in (
        ("q1", "g1", "R1", 0.2, "0.001"),
        ("q1", "g1", "R3", 0.3, "0.002"),
        ("q1", "g1", "R5", 0.4, "0.003"),
        ("q1", "g1", "R6a", 0.5, "0.004"),
        ("q1", "g1", "R6b", 0.6, "0.005"),
    ):
        rows.append(
            {
                "query_id": query,
                "group_id": group,
                "hop": 3,
                "arm": arm,
                "answer_f1": f1,
                "answer_em": f1,
                "visible_evidence_recall": 0.5,
                "complete_evidence_coverage": False,
                "cost_cny": cost,
            }
        )
    summary = experiment.summarize(rows)
    paired = summary["by_hop"]["3"]["paired_f1"]["R6b-R1"]
    assert paired["pairs"] == 1
    assert paired["cluster_bootstrap_95_ci"] == pytest.approx([0.4, 0.4])
    assert Decimal(paired["mean_incremental_cost_cny"]) == Decimal("0.004")


def test_fresh_exposure_claim_is_exclusive_and_binds_frozen_scope(tmp_path):
    scope = {"fresh_confirmation": {"query_ids": ["q1", "q2"], "query_ids_sha256": "abc"}}
    marker = tmp_path / "exposure.json"
    experiment.claim_exposure(marker, run_id="run1", scope=scope, build_sha="build")
    saved = json.loads(marker.read_text(encoding="utf-8"))
    assert saved["scope_sha256"] == "abc"
    assert saved["query_count"] == 2
    with pytest.raises(FileExistsError):
        experiment.claim_exposure(marker, run_id="run2", scope=scope, build_sha="build")


@pytest.mark.asyncio
async def test_case_executes_r6_arms_with_one_shared_decomposition_receipt(tmp_path):
    class Engine:
        def encode(self, chunks):
            return chunks

        def recall(self, query, chunks, vectors):
            return chunks

        def rerank(self, query, chunks):
            return [
                dict(row, rerank_score=float(len(chunks) - index))
                for index, row in enumerate(chunks)
            ]

    doc = "q1::paragraph::0"
    units = [{"document_id": doc, "ordinal": 0, "title": "Source", "text": "Paris is the capital."}]
    seen_keys = []

    def handler(request):
        payload = json.loads(request.content)
        seen_keys.append(payload["messages"][0]["content"])
        assert payload["temperature"] == 0 and payload["enable_thinking"] is False
        if payload["max_tokens"] == 256:
            content = '["Which city is the capital?", "What is its country?"]'
        else:
            content = '{"answer":"Paris","unanswerable":false,"ids":[0]}'
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 12},
            },
        )

    generation, selection = experiment.prior._validated_configs()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://mock.invalid/v1/"
    ) as client:
        with (tmp_path / "ledger.jsonl").open("x", encoding="utf-8") as stream:
            meter = experiment.prior.P1Meter(stream, [], ceiling=experiment.CAP)
            rows = await experiment.execute_new_case(
                engine=Engine(),
                gpu_lock=asyncio.Lock(),
                meter=meter,
                client=client,
                run_id="run1",
                cohort="historical_diagnosis",
                query_id="q1",
                group_id="g1",
                question="Which city is the capital?",
                units=units,
                gold={"answers": ["Paris"], "documents": [doc], "hops": 2},
                generation=generation,
                selection=selection,
                arms=("R6a", "R6b"),
            )
    assert [row["arm"] for row in rows] == ["R6a", "R6b"]
    assert rows[0]["answer_f1"] == rows[1]["answer_f1"] == 1.0
    shared_key = "run1/historical_diagnosis/q1/R6/decompose"
    assert rows[0]["receipt_keys"].count(shared_key) == 1
    assert rows[1]["receipt_keys"].count(shared_key) == 1
    assert rows[0]["shared_decomposition_cost_cny"] == rows[1]["shared_decomposition_cost_cny"]
    assert rows[1]["standalone_latency_ms"] >= (
        rows[1]["observed_arm_wall_ms"] + rows[1]["shared_preparation_ms"]
    )
    assert rows[1]["whole_case_wall_ms"] > 0
    assert "observed paired run" in rows[1]["latency_accounting"]
    for row in rows:
        assert row["raw_common_candidate_pool_complete_evidence"] is True
        assert row["fused_shortlist_complete_evidence"] is True
        assert row["model_visible_complete_evidence_coverage"] is True
    events = [
        json.loads(line)
        for line in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert (
        sum(
            row.get("event") == "reserve" and row.get("logical_key") == shared_key for row in events
        )
        == 1
    )
    assert all("content" not in stage for result in rows for stage in result["stages"].values())
