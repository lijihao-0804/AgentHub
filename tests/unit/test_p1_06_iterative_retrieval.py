import asyncio
import json

import httpx
import pytest

from benchmarks.experiments.e4_rag_e2e import p1_06_iterative_retrieval as experiment
from benchmarks.experiments.e4_rag_e2e.p1_06_iterative_retrieval import _rewrite, summarize
from benchmarks.experiments.e4_rag_e2e.p1_06_retrieval import merge_candidates, rewrite_messages


def test_second_recall_adds_new_chunks_and_preserves_first_recall_order():
    first = {"chunk_id": "first", "document_id": "a", "text": "Initial evidence"}
    second = {"chunk_id": "second", "document_id": "b", "text": "Bridge evidence"}
    assert merge_candidates([first], [second, dict(first)]) == [first, second]
    with pytest.raises(ValueError, match="conflicting evidence"):
        merge_candidates([first], [dict(first, document_id="wrong-source")])


def test_rewrite_only_receives_top_five_and_rejects_missing_or_same_query():
    question = "Which region contains the city?"
    ranked = [{"text": f"passage {index}"} for index in range(6)]
    user_payload = json.loads(rewrite_messages(question, ranked)[1]["content"])
    assert user_payload == {"question": question, "passages": [f"passage {i}" for i in range(5)]}
    receipt = {"event": "settle", "finish_reason": "stop", "content": '{"query":"City location"}'}
    assert _rewrite(receipt, question) == "City location"
    assert _rewrite(dict(receipt, finish_reason="length"), question) is None
    assert _rewrite(dict(receipt, content=json.dumps({"query": question})), question) is None


def test_paired_bootstrap_uses_complete_answers_and_their_support_groups():
    rows = []
    for query_id, group, r1, r3, r5 in (
        ("a", "shared", 0, 0.5, 1),
        ("b", "shared", 0, 0.5, 1),
        ("c", "other", 0, 0.5, None),
    ):
        for arm, f1 in zip(("R1", "R3", "R5"), (r1, r3, r5), strict=True):
            rows.append({
                "query_id": query_id, "group_id": group, "hop": 3,
                "arm": arm, "answer_f1": f1, "answer_em": f1,
                "visible_evidence_recall": 0.5, "complete_evidence_coverage": False,
                "pool_evidence_recall": 1.0, "pool_complete_evidence": True,
                "cost_cny": "0.002", "latency_ms": 100, "selector_valid": True,
                "rewritten": arm == "R5",
            })
    paired = summarize(rows)["overall"]["paired"]["R5-R3"]
    assert (paired["pairs"], paired["groups"], paired["delta_f1"]) == (2, 1, 0.5)
    assert paired["bootstrap_95_ci"] == [0.5, 0.5]


def test_unexpected_runner_errors_mark_in_progress_cohorts_blocked():
    summary = {"status": "RUNNING", "cohorts": {
        "historical_diagnosis": {"status": "SUCCEEDED"},
        "fresh_confirmation": {"status": "RUNNING"},
    }}

    experiment._mark_blocked(summary, TypeError("bad receipt schema"))

    assert summary["status"] == "BLOCKED"
    assert summary["cohorts"]["historical_diagnosis"] == {"status": "SUCCEEDED"}
    assert summary["cohorts"]["fresh_confirmation"] == {
        "status": "BLOCKED", "error": "TypeError"
    }


@pytest.mark.asyncio
async def test_three_arms_use_six_mock_http_calls_and_the_real_meter(tmp_path):
    class Engine:
        def encode(self, chunks):
            return chunks

        def recall(self, query, chunks, vectors):
            return chunks

        def rerank(self, question, chunks):
            return [dict(chunk, rerank_score=1.0) for chunk in chunks]

    qid = "synthetic-q1"
    doc_id = f"{qid}::paragraph::0"
    units = [{"document_id": doc_id, "ordinal": 0, "title": "Bridge", "text": "Paris."}]
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload["max_tokens"])
        assert payload["temperature"] == 0 and payload["enable_thinking"] is False
        system_message = payload["messages"][0]["content"]
        if payload["max_tokens"] == 256:
            result = '{"query":"Find the city named in the source"}'
        elif "complementary passages" in system_message:
            result = '{"ids":[0]}'
        else:
            result = '{"answer":"Paris","unanswerable":false}'
        return httpx.Response(200, json={
            "model": payload["model"],
            "choices": [{"message": {"content": result}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 32, "completion_tokens": 12},
        })

    generation, selection = experiment.prior._validated_configs()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.invalid/v1/"
    ) as client:
        with (tmp_path / "ledger.jsonl").open("x", encoding="utf-8") as ledger:
            meter = experiment.prior.P1Meter(ledger, [], ceiling=experiment.CAP)
            rows = await experiment.execute_case(
                engine=Engine(), gpu_lock=asyncio.Lock(), meter=meter, client=client,
                key="no-provider", query_id=qid, group_id="group", question="Which city?",
                units=units, gold={"documents": [doc_id], "answers": ["Paris"], "hops": 2},
                generation=generation, selection=selection,
            )
    assert seen == [1024, 1024, 1024, 256, 1024, 1024]
    assert rows[-1]["rewritten"] and rows[-1]["stages"]["answer"]["prompt_tokens"] == 32
    assert [row["answer_f1"] for row in rows] == [1.0] * 3
