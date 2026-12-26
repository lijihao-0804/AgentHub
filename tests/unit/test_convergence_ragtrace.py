"""Synthetic provider and SQL boundaries, real retrieval, admission and trace projection."""

import asyncio
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from apps.api.retrieval_projection import project_retrieval_trace
from packages.knowledge.contracts import KnowledgeProviderError, RetrievalStrategy
from packages.knowledge.evidence_records import EvidenceTextBudget
from packages.knowledge.evidence_set_retriever import EvidenceSetKnowledgeRetriever
from tests.unit.test_knowledge_candidate_selection import _RecordingTraceSink
from tests.unit.test_knowledge_context_budget_selection import _context, _query, _retriever

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("projection", [None, "compact_v1"])
async def test_distinct_recall_and_exclusive_candidate_outcomes(monkeypatch, projection):
    texts = {
        "small": "synthetic body",
        "big": "长" * 2000,
        "low": "low",
        "late": "late",
        "cut": "cut",
    }
    reader, ranker = _retriever(
        monkeypatch, texts=texts, scores=dict(big=4, small=3, late=2, low=0)
    )
    reader.trace_sink = _RecordingTraceSink()
    reader.vector_index.chunk_ids = ("small", "small", "stale", *list(texts)[1:], "outside")
    result = await reader.retrieve_with_trace(
        _context(),
        _query(
            candidate_top_k=6,
            rerank_top_k=4,
            final_top_k=1,
            min_rerank_score=1,
            evidence_projection=projection,
            context_budget_bytes=1700,
        ),
    )
    assert ranker.received == ("small", "big", "low", "late")
    assert [e.chunk_id for e in result.evidence] == ["small"]
    trace = result.trace
    assert [e.rank for e in trace.dense.results] == [1, 3, 4, 5, 6, 7, 8]
    assert trace.dense.results == trace.sparse.results
    flow = trace.fusion.metadata
    assert flow["recalled_count"] == 7
    assert flow["candidate_outcomes"] == [
        "admitted",
        "not_hydrated",
        "budget",
        "below_floor",
        "count_limit",
        "selection_limit",
    ]
    assert flow["rerank_order"] == [3, 1, 5, 4]
    assert flow["admitted_ranks"] == [1]
    attrs = next(a for name, a, *_ in reader.trace_sink.ended if name == "knowledge.retrieve")
    assert attrs["dense_result_count"] == attrs["sparse_result_count"] == 7
    assert attrs["rerank_output_count"] == 4
    assert attrs["final_count"] == attrs["dropped_budget"] == 1
    public = project_retrieval_trace(trace)
    assert public.fused.metadata == flow
    assert "synthetic body" not in public.model_dump_json()
    assert "question" not in str(asdict(trace))


async def test_no_second_estimate_and_no_rerank_for_dense(monkeypatch):
    reader, ranker = _retriever(
        monkeypatch, texts={"large": "abc", "small": "b", "tail": "c"}, scores={}
    )
    estimate = Mock(side_effect=len)
    reader.trace_sink = _RecordingTraceSink()
    result = await reader.retrieve_with_trace(
        _context(),
        _query(strategy=RetrievalStrategy.DENSE, final_top_k=1),
        text_budget=EvidenceTextBudget(1, estimate),
    )
    assert estimate.call_count == 2 and not ranker.received
    assert result.trace.fusion.results == ()
    flow = result.trace.fusion.metadata
    assert flow["candidate_outcomes"] == ["budget", "admitted", "count_limit"]
    assert flow["rerank_order"] == []
    assert flow["admitted_ranks"] == [2]
    attrs = reader.trace_sink.ended[-1][1]
    assert attrs["rerank_input_count"] == attrs["rerank_output_count"] == 0


async def test_sentence_fallback_does_not_log_provider_text(monkeypatch):
    reader, ranker = _retriever(monkeypatch, texts={"one": "test sentence."}, scores={})
    reader.trace_sink = _RecordingTraceSink()
    ranker.rerank = Mock(side_effect=[(1.0,), KnowledgeProviderError("private body", "secret")])
    result = await reader.retrieve_with_trace(
        _context(), _query(rerank_method="sentence_evidence_v1")
    )
    assert len(result.evidence) == 1 and ranker.rerank.call_count == 2
    assert "private body" not in str(asdict(result.trace))
    assert reader.trace_sink.ended[-1][1]["rerank_fallback"] == "INVALID_RERANK_RESULT"


async def test_exclusion_receipt_counts_once_without_revealing_ids(monkeypatch):
    reader, ranker = _retriever(monkeypatch, texts={"ok": "valid"}, scores={"ok": 1})
    # Simulate a provider returning two points for an excluded chunk even on
    # the filtered request. The unfiltered receipt must remain count-only.
    reader.vector_index.chunk_ids = ("excluded-id", "excluded-id", "ok")
    result = await reader.retrieve_with_trace(
        _context(), _query(excluded_chunk_ids=("excluded-id",))
    )
    assert ranker.received == ("ok",)
    assert result.trace.rerank.metadata == {"excluded_match_count": 1}
    assert "excluded-id" not in str(asdict(result.trace))
    assert result.trace.fusion.metadata["recalled_count"] == 1


@pytest.mark.parametrize("budget", [None, 64000])
async def test_overlap_counts_only_once_and_documents_are_distinct(monkeypatch, budget):
    reader, _ = _retriever(
        monkeypatch, texts=dict(a="abc", b="bc", c="d"), scores=dict(a=3, b=2, c=1)
    )
    chunks = await reader._load_chunks(None)
    for key, (left, right) in zip("abc", [(0, 3), (1, 3), (3, 4)], strict=True):
        chunk = chunks[key][0]
        chunk.locator = {"char_start": left, "char_end": right}
        chunks[key] = (chunk, *chunks["a"][1:])
    monkeypatch.setattr(reader, "_load_chunks", AsyncMock(return_value=chunks))
    result = await reader.retrieve_with_trace(_context(), _query(context_budget_bytes=budget))
    flow = result.trace.fusion.metadata
    assert flow["candidate_outcomes"] == ["admitted", "overlap", "admitted"]
    assert flow["admitted_document_count"] == 1
    assert [e.chunk_id for e in result.evidence] == ["a", "c"]


@pytest.mark.parametrize("fault", ["decomposition", "hop_rerank", None])
async def test_multihop_fallback_keeps_original_pool_once(monkeypatch, fault):
    base, ranker = _retriever(
        monkeypatch, texts=dict(a="a", b="b", c="c", d="d"), scores=dict(a=4, b=3, c=2, d=1)
    )
    original = ranker.rerank

    def score(question, candidates):
        if question == "question":
            return original(question, candidates)
        if fault == "hop_rerank":
            raise KnowledgeProviderError("RERANKER_INFERENCE_FAILED", "private body")
        return (1, 2, 3, 4)

    ranker.rerank = Mock(side_effect=score)
    reader = EvidenceSetKnowledgeRetriever(base, SimpleNamespace(), product_fallback=True)
    reader._complete = AsyncMock(
        return_value="[]" if fault == "decomposition" else '["hop A","hop B"]'
    )
    query = _query(candidate_top_k=4, final_top_k=2, context_budget_bytes=64000)
    (result,) = await reader.retrieve_adaptive(
        _context(),
        [query],
        asyncio.Semaphore(1),
        selector="per_hop_rerank",
        per_hop_complementary=False,
    )
    details = result.trace.fusion.metadata["evidence_set"]
    assert details["fallback_stage"] == fault
    assert reader._complete.await_count == 1
    assert sum(call.args[0] == "question" for call in ranker.rerank.call_args_list) == 1
    assert [e.chunk_id for e in result.evidence] == (["a", "b"] if fault else ["d", "c"])
    assert details["pool_outcomes"] == (
        ["admitted", "admitted", "count_limit", "count_limit"]
        if fault
        else ["hop_limit", "count_limit", "admitted", "admitted"]
    )
    assert "private body" not in str(asdict(result.trace))
    assert "hop A" not in str(asdict(result.trace))
    assert "pool_outcomes" not in result.trace.evidence_set.metadata


async def test_post_rerank_fallback_and_budget_are_separate(monkeypatch):
    base, ranker = _retriever(
        monkeypatch, texts={"a": "X" * 3000, "b": "B", "c": "C"}, scores=dict(a=3, b=2, c=1)
    )
    ranker.rerank = Mock(wraps=ranker.rerank)
    error = ValueError("private body")
    error.code = "private body"
    selector = SimpleNamespace(select=AsyncMock(side_effect=error))
    reader = EvidenceSetKnowledgeRetriever(base, selector, product_fallback=True)
    result = await reader.retrieve_with_trace(
        _context(), _query(final_top_k=1, context_budget_bytes=1600)
    )
    assert [e.chunk_id for e in result.evidence] == ["b"]
    assert ranker.rerank.call_count == selector.select.await_count == 1
    assert result.trace.evidence_set.metadata["status"] == "fallback"
    assert result.trace.evidence_set.metadata["reason"] == "ValueError"
    details = result.trace.fusion.metadata["evidence_set"]
    assert details["fallback_stage"] == "selector"
    assert details["pool_outcomes"] == ["budget", "admitted", "count_limit"]
    assert "private body" not in str(asdict(result.trace))


async def test_empty_scope_has_zero_counts_and_does_not_search(monkeypatch):
    reader, _ = _retriever(monkeypatch, texts={}, scores={})
    monkeypatch.setattr(reader, "_snapshot_scope", AsyncMock(return_value=(None, None, ())))
    reader.vector_index = Mock()
    reader.trace_sink = _RecordingTraceSink()
    result = await reader.retrieve_with_trace(_context(), _query())
    assert not reader.vector_index.mock_calls
    assert result.trace.fusion.metadata["candidate_outcomes"] == []
    attrs = reader.trace_sink.ended[-1][1]
    assert attrs["recalled_count"] == attrs["final_count"] == attrs["admitted_document_count"] == 0
