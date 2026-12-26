"""Synthetic paired diagnostic only. No model, service, corpus or filesystem inputs."""

import json

import pytest

from scripts import convergence_retrieval as probe


def _numeric(value):
    if isinstance(value, dict):
        for child in value.values():
            _numeric(child)
    elif isinstance(value, list):
        for child in value:
            _numeric(child)
    else:
        assert type(value) in (float, int)


@pytest.mark.asyncio
async def test_shared_trace_fixed_budget_and_observed_regressions():
    report = await probe.evaluate()
    _numeric(report)
    json.dumps(report, allow_nan=False)
    assert report["dense_index_count"] == report["sparse_index_count"] == len(probe.CHUNKS)
    rows = report["single"] + report["multi"]
    assert sorted(row["index"] for row in rows) == list(range(len(probe.QUESTIONS)))
    for row in rows:
        assert row["dense_calls"] == row["sparse_calls"] == 1
        assert row["query_encoded_bytes"] == 2 * len(probe.QUESTIONS[row["index"]].encode())
        assert row["retrieval_us"] >= 0
        assert row["recall"]["added"] == row["recall"]["lost"] == 0
        for arm in ("base", "trial"):
            assert row[arm]["evidence_bytes"] <= report["budget_bytes"]
            assert row[arm]["latency_us"] >= 0
            assert row[arm]["model_chunks"] <= row[arm]["budget_chunks"] <= 3
            hits = [row[stage][arm + "_hits"] for stage in probe.STAGES]
            assert hits == sorted(hits, reverse=True)
        for stage in probe.STAGES:
            counts = row[stage]
            assert counts["net"] == counts["added"] - counts["lost"]
            assert counts["base_hits"] + counts["net"] == counts["trial_hits"]
    assert all(row["support_docs"] == 1 for row in report["single"])
    assert all(row["support_docs"] > 1 for row in report["multi"])
    multi = report["totals"]["multi"]
    assert multi["model"]["lost_complete"] > 0
    assert multi["model"]["gained_complete"] > 0
    assert multi["trial"]["extra_rerank_pairs"] > 0
    assert multi["base"]["extra_rerank_pairs"] == 0
    assert report["totals"]["single"]["trial"]["fallback"] > 0
    assert any(
        row["rerank"]["base_complete"] and not row["budget"]["base_complete"] for row in rows
    )
    assert any(
        row["budget"]["trial_complete"] and not row["model"]["trial_complete"] for row in rows
    )


def test_same_doc_counts_once_and_a_wrong_chunk_cannot_satisfy_support():
    support = ("a1", "a2", "b1")
    size, counts = probe._paired([{"a1", "a2"}] * 4, [{"a3", "b1"}] * 4, support)
    assert size == 2
    assert counts["model"]["base_hits"] == counts["model"]["trial_hits"] == 1
    assert counts["model"]["added"] == counts["model"]["lost"] == 1
    assert counts["model"]["trial_complete"] == 0


@pytest.mark.asyncio
async def test_gold_changes_scores_only_and_no_delivery_means_no_hit(monkeypatch):
    received = []

    def record(request):
        received.append(request.messages)
        return []

    first = await probe.evaluate(receiver=record)
    split = len(received)
    assert split == 2 * len(probe.QUESTIONS)
    monkeypatch.setattr(probe, "GOLD", (("b1",),) * len(probe.QUESTIONS))
    second = await probe.evaluate(receiver=record)
    assert received[:split] == received[split:]
    assert first["multi"] and not second["multi"]
    assert any(row["budget"]["trial_hits"] for row in first["multi"])
    for row in first["single"] + first["multi"]:
        assert row["model"]["trial_hits"] == row["model"]["base_hits"] == 0


@pytest.mark.asyncio
async def test_timeout_reuses_original_ranking_without_retrieval_retry():
    class Timeout:
        def rerank(self, query, candidates):
            raise TimeoutError("synthetic-private")

    report = await probe.evaluate(reranker=Timeout())
    assert "synthetic-private" not in json.dumps(report)
    for row in report["multi"]:
        assert row["trial"]["fallback"] == 1
        assert row["trial"]["extra_rerank_pairs"] == row["shared_rerank_pairs"]
        assert row["dense_calls"] == row["sparse_calls"] == 1
        for stage in probe.STAGES:
            assert row[stage]["lost"] == row[stage]["added"] == 0


@pytest.mark.asyncio
async def test_tiny_budget_does_not_promote_rerank_hits_to_model():
    report = await probe.evaluate(budget=2)
    assert report["totals"]["multi"]["rerank"]["trial_hits"] > 0
    for row in report["single"] + report["multi"]:
        for arm in ("base", "trial"):
            assert row[arm]["budget_chunks"] == row[arm]["model_chunks"] == 0
