from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.knowledge.contracts import (
    RetrievalQuery,
    RetrievalResult,
    RetrievalTrace,
    RetrievalTraceStage,
    RetrievedEvidence,
)
from packages.knowledge.evidence_set import EvidenceSetPlan
from packages.knowledge.evidence_set_retriever import EvidenceSetKnowledgeRetriever
from packages.knowledge.multihop_strategies import (
    context_receipt,
    parse_subquestions,
    retrieval_features,
    round_robin_rerank,
)
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelResponse,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)


def evidence(count):
    return tuple(
        RetrievedEvidence(
            "doc",
            "revision",
            str(i),
            "fixture",
            {},
            f"passage {i} topic",
            1.0,
            8.5 if i == 0 else -2.0,
            {},
        )
        for i in range(count)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [5, 12])
async def test_adaptive_route_calls_selector_only_for_sufficient_positive_signal(count):
    rows = evidence(count)
    stage = RetrievalTraceStage(0, ())
    retriever = SimpleNamespace(
        retrieve_with_trace=AsyncMock(
            return_value=RetrievalResult(
                rows, RetrievalTrace("snapshot", stage, stage, stage, stage, 0)
            )
        )
    )
    selector = SimpleNamespace(
        select=AsyncMock(return_value=EvidenceSetPlan((rows[2],), (rows[2].chunk_id,)))
    )
    query = RetrievalQuery("Which topic?", "base", "snapshot", context_budget_bytes=8000)
    reader = EvidenceSetKnowledgeRetriever(retriever, selector, strategy="adaptive_complementary")
    result = await reader.retrieve_with_trace(None, query)
    if count == 12:
        assert len(retrieval_features(query.text, rows)) == 6
        selector.select.assert_awaited_once()
        assert result.evidence == (rows[2],)
    else:
        selector.select.assert_not_awaited()
        assert result.evidence == rows


def test_per_hop_fusion_and_context_identity_preserve_exact_order():
    rows = evidence(5)
    queries = parse_subquestions('["anchor","bridge"]')
    reranker = SimpleNamespace(
        rerank=lambda q, _: (5, 4, 3, 2, 1) if q == "anchor" else (1, 2, 3, 4, 5)
    )
    selected = round_robin_rerank(reranker, queries, rows, limit=4)
    assert [row.chunk_id for row in selected] == ["0", "4", "1", "3"]
    records = [{"chunk_id": row.chunk_id, "snippet": row.text} for row in selected]
    frozen = context_receipt(records)
    assert len(frozen["selected_passages"]) == 4
    assert (
        frozen["final_prompt_context_hash"]
        != context_receipt(list(reversed(records)))["final_prompt_context_hash"]
    )
    assert all("snippet" not in row for row in frozen["selected_passages"])
    with pytest.raises(ValueError):
        parse_subquestions('["anchor","ANCHOR"]')


@pytest.mark.asyncio
@pytest.mark.parametrize("output, count", [('["anchor","bridge"]', 2), ("invalid", 1)])
async def test_product_per_hop_uses_bounded_gateway_and_falls_back(output, count):
    workspace = uuid4()
    plan = ResolvedModelExecutionPlan(
        ResolvedModelExecutionProfile(
            uuid4(),
            workspace,
            uuid4(),
            "test",
            "stub",
            Decimal(0),
            1024,
            Decimal(5),
            ModelCapabilities(max_context_tokens=16_000),
        )
    )
    gateway = SimpleNamespace(
        generate_resolved=AsyncMock(
            side_effect=[
                ModelResponse(output, "test", "stub"),
                ModelResponse('{"selected_ids":[0,1]}', "test", "stub"),
            ]
        )
    )
    rows = evidence(5)
    stage = RetrievalTraceStage(0, ())
    retriever = SimpleNamespace(
        retrieve_with_trace=AsyncMock(
            return_value=RetrievalResult(
                rows, RetrievalTrace("snapshot", stage, stage, stage, stage, 0)
            )
        ),
        reranker=SimpleNamespace(
            rerank=lambda q, _: (5, 4, 3, 2, 1) if q == "anchor" else (1, 2, 3, 4, 5)
        ),
    )
    context = SimpleNamespace(workspace_id=str(workspace))
    reader = EvidenceSetKnowledgeRetriever.for_product(
        retriever, (gateway, plan), context, strategy="per_hop_rerank"
    )
    result = await reader.retrieve_with_trace(
        context,
        RetrievalQuery("Question?", "base", "snapshot", final_top_k=2, context_budget_bytes=8000),
    )
    assert gateway.generate_resolved.await_count == count
    assert result.evidence == ((rows[0], rows[4]) if count == 2 else rows[:2])
