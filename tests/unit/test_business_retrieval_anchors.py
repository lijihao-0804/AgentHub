"""Offline regression at the production retriever and recorded model boundaries."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.knowledge.contracts import (
    RetrievalQuery,
    RetrievalResult,
    RetrievalTrace,
    RetrievalTraceStage,
    RetrievedEvidence,
)
from packages.knowledge.evidence_set_retriever import EvidenceSetKnowledgeRetriever
from packages.knowledge.multihop_strategies import round_robin_rerank
from scripts import convergence_retrieval as probe


def _pool(docs):
    return tuple(
        RetrievedEvidence(doc, doc + "-rev", str(i), "local", {}, f"chunk {i}", 1, 10 - i, {})
        for i, doc in enumerate(docs)
    )


class _Ranks:
    def rerank(self, question, candidates):
        return [int(item.chunk_id in question) for item in candidates]


@pytest.mark.parametrize(
    ("docs", "hops", "expected"),
    [
        ("AAAB", ("0", "3"), "031"),
        ("AABC", ("0", "3"), "012"),  # keep the intervening duplicate before B
        ("AAAB", ("0", "2", "3"), "012"),  # same-document hop winner
        ("AAAB", ("0", "23"), "012"),  # tied challenger
        ("AAABC", ("3", "4"), "012"),  # no agreement on the original prefix
        ("AAABBC", ("0", "3", "4", "5"), "035"),
    ],
)
def test_only_trailing_repeats_can_yield_to_unique_hop_winners(docs, hops, expected):
    pool = _pool(docs)
    result = round_robin_rerank(_Ranks(), hops, pool, limit=3, protect_baseline=True)
    assert all(item is pool[int(i)] for item, i in zip(result, expected, strict=True))


@pytest.mark.parametrize(
    ("detail", "facet", "revision"),
    [
        ("独立约束是补签时间", "补签时间", "A-rev"),
        ("the escalation window", "escalation", "A-rev"),
        ("same object in another revision", "ignored", "next-rev"),
    ],
)
def test_same_document_cannot_evict_a_new_query_facet_or_revision(detail, facet, revision):
    pool = list(_pool("AAAB"))
    pool[2] = replace(pool[2], document_revision_id=revision, text=detail)
    result = round_robin_rerank(
        _Ranks(), ("0", f"3 {facet}"), tuple(pool), limit=3, protect_baseline=True
    )
    assert result == tuple(pool[:3])


@pytest.mark.asyncio
@pytest.mark.parametrize(("oversize", "expected"), [(None, "031"), (3, "012"), (0, "123")])
async def test_production_dispatch_preserves_scope_and_byte_backfill(oversize, expected):
    pool = _pool("AAAB")
    if oversize is not None:
        pool = tuple(
            replace(item, text="长" * 1000) if i == oversize else item
            for i, item in enumerate(pool)
        )
    stage = RetrievalTraceStage(0, ())
    trace = RetrievalTrace(str(probe.SNAP), stage, stage, stage, stage, 0)
    base = SimpleNamespace(
        retrieve_with_trace=AsyncMock(return_value=RetrievalResult(pool, trace)), reranker=_Ranks()
    )
    selector = SimpleNamespace(select=AsyncMock())
    reader = EvidenceSetKnowledgeRetriever(
        base, selector, product_fallback=True, strategy="anchored_per_hop"
    )
    reader._complete = AsyncMock(return_value='["0", "3"]')
    query = RetrievalQuery(
        "synthetic",
        str(probe.KB),
        str(probe.SNAP),
        final_top_k=3,
        candidate_top_k=4,
        context_budget_bytes=1000,
        min_rerank_score=0.5,
    )
    result = await reader.retrieve_with_trace(probe.CONTEXT, query)
    base.retrieve_with_trace.assert_awaited_once_with(
        probe.CONTEXT, replace(query, final_top_k=4, context_budget_bytes=None)
    )
    reader._complete.assert_awaited_once()
    selector.select.assert_not_awaited()
    assert all(item is pool[int(i)] for item, i in zip(result.evidence, expected, strict=True))
    assert result.trace.evidence_set.metadata["selector"] == "anchored_per_hop"


@pytest.mark.asyncio
async def test_protected_delivery_recovers_without_increasing_work_or_hiding_old_loss():
    old = await probe.evaluate()
    new = await probe.evaluate(anchored=True)
    for group in ("single", "multi"):
        for before, after in zip(old[group], new[group], strict=True):
            for key in ("extra_rerank_pairs", "extra_rerank_bytes"):
                assert before["trial"][key] == after["trial"][key]
            assert after["trial"]["evidence_bytes"] <= old["budget_bytes"]
            assert all(after[stage]["lost"] == 0 for stage in probe.STAGES)
    assert old["totals"]["multi"]["budget"]["lost"] == 0
    assert old["totals"]["multi"]["model"]["lost"] == 1
    assert new["totals"]["multi"]["model"]["net"] == 2
    assert new["totals"]["single"]["budget"]["trial_complete"] == 3
    empty = await probe.review(anchored=True, receiver=lambda _: [])
    assert not empty["gained_complete"]


@pytest.mark.asyncio
async def test_scoring_labels_cannot_affect_protected_requests(monkeypatch):
    received = []

    def record(request):
        received.append(request.messages)
        return probe._record_request(request)

    await probe.evaluate(anchored=True, receiver=record)
    split = len(received)
    monkeypatch.setattr(probe, "GOLD", (("b1",),) * len(probe.QUESTIONS))
    await probe.evaluate(anchored=True, receiver=record)
    assert split == 2 * len(probe.QUESTIONS)
    assert received[:split] == received[split:]


@pytest.mark.asyncio
async def test_tight_admission_and_invalid_scores_do_not_claim_recovery():
    tight = await probe.evaluate(anchored=True, budget=2)
    assert tight["totals"]["multi"]["rerank"]["added"] > 0
    assert tight["totals"]["multi"]["model"]["trial_hits"] == 0
    invalid = SimpleNamespace(rerank=lambda q, items: [float("nan")] * len(items))
    report = await probe.evaluate(anchored=True, reranker=invalid)
    for row in report["multi"]:
        assert row["trial"]["fallback"] == 1
        assert not row["distinct_evidence"]
        assert row["dense_calls"] == row["sparse_calls"] == 1
