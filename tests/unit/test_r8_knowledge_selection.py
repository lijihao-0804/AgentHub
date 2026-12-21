"""A short decomposition fits even when the subsequent candidate view cannot."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from benchmarks.public_rag.consumer_replay import _Session
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.tools.builtins.search_knowledge import search_knowledge
from tests.unit.test_c2_auxiliary_input_limits import frozen
from tests.unit.test_complementary_search_product import fixture
from tests.unit.test_k5_published_per_hop import _publish_and_bind


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_per_hop_when_only_decomposition_fits(enabled):
    tool, _ = await _publish_and_bind(enabled)
    ctx, _, base, gateway = fixture('["anchor","bridge"]')
    spec = frozen(workspace=512, reserve=128)
    ctx = replace(ctx, selector_binding=(gateway, spec.model_plan, {"workspace_input_limit": 512}))
    pool = base.retrieve_with_trace.return_value
    rows = tuple(replace(item, text="证据" * 300) for item in pool.evidence)
    base.retrieve_with_trace.return_value = replace(pool, evidence=rows)
    base.reranker = SimpleNamespace(
        rerank=lambda question, _: (3, 2, 1) if question == "anchor" else (1, 2, 3)
    )
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        result = await search_knowledge(ctx, tool, {"query": "Where?"}, _Session, retriever=base)
    gateway.generate_resolved.assert_awaited_once()
    assert gateway.generate_resolved.await_args.args[1].primary.max_tokens == 128
    assert [record["source"] for record in ledger.records] == ["tier3_decomposition"]
    (receipt,) = result["evidence_selection"]
    assert receipt["status"] == ("fallback" if enabled else "direct")
    if enabled:
        assert receipt["reason"] == "AGENT_CONTEXT_BUDGET_EXCEEDED"
    expected = [rows[0], rows[1 if enabled else 2]]
    assert [r["chunk_id"] for r in result["results"]] == [r.chunk_id for r in expected]
    assert [(r["chunk_id"], r["document_revision_id"]) for r in result["evidence_refs"]] == [
        (r.chunk_id, r.document_revision_id) for r in expected
    ]
