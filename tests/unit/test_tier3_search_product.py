"""Offline production Tier3 routing, admission and dispatch accounting."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchmarks.public_rag.consumer_replay import _Session
from packages.agent_runtime.publish import _validate_retrieval_config
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import (
    capture_auxiliary_model_calls,
    execution_deadline,
)
from packages.knowledge.contracts import KnowledgeProviderError
from packages.model_gateway.errors import (
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
)
from packages.tools.builtins.search_knowledge import search_knowledge
from tests.unit.test_complementary_search_product import fixture, sources


def adaptive(*outputs):
    ctx, tool, base, gateway = fixture()
    profile = _validate_retrieval_config(
        {
            "evidence_set_selector": "tier3_adaptive",
            "final_top_k": 2,
            "context_budget_bytes": 8000,
        }
    )
    tool = replace(tool, retrieval_config={**tool.retrieval_config, **profile})
    response = gateway.generate_resolved.return_value
    gateway.generate_resolved.side_effect = [
        replace(response, content=value) if isinstance(value, str) else value for value in outputs
    ]
    return ctx, tool, base, gateway


async def search(ctx, tool, base, **args):
    return await search_knowledge(
        ctx, tool, {"query": "private query", **args}, _Session, retriever=base
    )


def test_publish_requires_bounded_rerank_profile():
    for config in ({"retrieval_strategy": "DENSE"}, {"candidate_top_k": 21}, {"final_top_k": 11}):
        with pytest.raises(AgentHubError):
            _validate_retrieval_config(
                {"evidence_set_selector": "tier3_adaptive", "context_budget_bytes": 8000, **config}
            )


@pytest.mark.asyncio
async def test_one_concurrent_route_for_all_snapshots_and_refill():
    ctx, tool, base, gateway = adaptive()
    tool = replace(tool, snapshot_refs=tool.snapshot_refs * 2)
    routed, fetched = asyncio.Event(), asyncio.Event()

    async def route(context, plan, request):
        routed.set()
        await fetched.wait()
        assert plan.primary.max_tokens == 16
        assert not plan.fallbacks and plan.retry_policy.max_attempts == 1
        return replace(gateway.generate_resolved.return_value, content="1")

    async def fetch(context, query):
        fetched.set()
        await routed.wait()
        assert query.final_top_k == 20 and query.document_title == "Title"
        return base.retrieve_with_trace.return_value

    gateway.generate_resolved.side_effect = route
    base.retrieve_with_trace.side_effect = fetch
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        async with asyncio.timeout(3):
            result = await search(ctx, tool, base, document_title="Title")
    assert base.retrieve_with_trace.await_count == 2
    assert [r["source"] for r in ledger.records] == ["tier3_router"]
    assert [r["arm"] for r in result["evidence_selection"]] == ["R1", "R1"]
    assert len(result["results"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["2", "invalid 3 or 1", "3"])
async def test_original_candidates_and_usage_by_stage(tier):
    outputs = [tier]
    expected = ["tier3_router"]
    if tier == "3":
        outputs.append('["first hop", "second hop"]')
        expected.append("tier3_decomposition")
    expected.append("complementary_selector")
    ctx, tool, base, gateway = adaptive(*outputs, '{"selected_ids":[0]}')
    base.components = SimpleNamespace(
        reranker=SimpleNamespace(rerank=Mock(return_value=(0.0, 1.0, 2.0)))
    )
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        result = await search(ctx, tool, base)
    assert [r["source"] for r in ledger.records] == expected
    assert all(r["usage"]["total_tokens"] == 38 and r["cost"] for r in ledger.records)
    assert result["evidence_selection"][0]["arm"] == ("R6b" if tier == "3" else "R3")
    assert "private" not in repr(result["evidence_selection"])
    assert result["evidence_selection"][0]["route_defaulted"] == tier.startswith("invalid")
    assert result["results"][0]["chunk_id"] == sources()[2 if tier == "3" else 0].chunk_id
    assert base.components.reranker.rerank.call_count == (2 if tier == "3" else 0)
    base.retrieve_with_trace.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["missing", "cost", "deadline", "admission", "prepare", "timeout", "bad_split"]
)
async def test_reuse_original_pool_and_count_only_dispatches(mode):
    ctx, tool, base, gateway = adaptive("3", "bad split")
    base.reranker = Mock()
    if mode == "missing":
        ctx = replace(ctx, selector_binding=None)
    elif mode == "admission":
        primary = ctx.selector_binding[1].primary
        primary = replace(
            primary, capabilities=replace(primary.capabilities, max_context_tokens=32)
        )
        ctx = replace(
            ctx, selector_binding=(gateway, replace(ctx.selector_binding[1], primary=primary))
        )
    elif mode in ("prepare", "timeout"):

        async def generate(context, plan, request, *, before_provider_attempt):
            if mode == "timeout":
                await before_provider_attempt()
            raise TimeoutError

        gateway.generate_resolved = generate
    with (
        capture_auxiliary_model_calls(allow_unpriced=mode != "cost") as ledger,
        execution_deadline(0.01 if mode == "deadline" else 30),
    ):
        result = await search(ctx, tool, base)
    assert [r["chunk_id"] for r in result["results"]] == [s.chunk_id for s in sources()[:2]]
    assert result["evidence_selection"][0]["status"] == "fallback"
    assert len(ledger.records) == {"timeout": 1, "bad_split": 2}.get(mode, 0)
    if mode == "timeout":
        assert ledger.records[0]["attempt_status"] == "UNKNOWN_TIMEOUT"
    base.retrieve_with_trace.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["retrieve", "auth", "cancel"])
async def test_sibling_cleanup_precedes_return(failure):
    ctx, tool, base, gateway = adaptive()
    routed, fetched = asyncio.Event(), asyncio.Event()
    done = set()

    async def route(*args):
        try:
            routed.set()
            await fetched.wait()
            if failure == "auth":
                raise ModelGatewayError(ModelGatewayErrorCode.MODEL_AUTH_FAILED)
            await asyncio.Future()
        finally:
            done.add("route")

    async def fetch(*args):
        try:
            fetched.set()
            await routed.wait()
            if failure == "retrieve":
                raise RuntimeError("retrieval failed")
            await asyncio.Future()
        finally:
            done.add("fetch")

    gateway.generate_resolved.side_effect = route
    base.retrieve_with_trace.side_effect = fetch
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        async with asyncio.timeout(3):
            task = asyncio.create_task(search(ctx, tool, base))
            if failure == "cancel":
                await routed.wait()
                await fetched.wait()
                task.cancel()
            with pytest.raises(
                {
                    "cancel": asyncio.CancelledError,
                    "retrieve": RuntimeError,
                    "auth": ModelGatewayError,
                }[failure]
            ):
                await task
    assert done == {"route", "fetch"}
    assert [r["attempt_status"] for r in ledger.records] == [
        "FAILED" if failure == "auth" else "UNKNOWN_TIMEOUT"
    ]


@pytest.mark.asyncio
async def test_failed_per_hop_rerank_skips_selection_and_reuses_originals():
    ctx, tool, base, gateway = adaptive("3", '["first", "second"]')
    base.reranker = SimpleNamespace(
        rerank=Mock(
            side_effect=KnowledgeProviderError(
                "RERANKER_INFERENCE_FAILED", "private provider response"
            )
        )
    )
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        result = await search(ctx, tool, base)
    assert gateway.generate_resolved.await_count == len(ledger.records) == 2
    assert result["evidence_selection"][0]["reason"] == "reranker_failed"
    assert [row["chunk_id"] for row in result["results"]] == [s.chunk_id for s in sources()[:2]]
    base.retrieve_with_trace.assert_awaited_once()


@pytest.mark.asyncio
async def test_rejected_completion_preserves_usage_and_cost():
    ctx, tool, base, gateway = adaptive()
    gateway.generate_resolved.side_effect = EmptyModelResponseError(
        output_limit_reached=True,
        response=replace(gateway.generate_resolved.return_value, content=""),
    )
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        result = await search(ctx, tool, base)
    assert result["evidence_selection"][0]["status"] == "fallback"
    (record,) = ledger.records
    assert record["attempt_status"] == "FAILED"
    assert record["usage"]["total_tokens"] == 38 and record["cost"]
