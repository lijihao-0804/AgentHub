"""Frozen graph -> published search -> auxiliary request admission, offline."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from benchmarks.public_rag.consumer_replay import CONTEXT, _Session, _spec
from packages.agent_runtime.context_budget import ContextBudgetPolicy
from packages.agent_runtime.context_policy import resolve_context_policy
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.model_gateway.context_metadata import ContextMetadata
from packages.tools.builtins.search_knowledge import search_knowledge
from tests.unit.test_complementary_search_product import fixture
from tests.unit.test_runtime_rag_evidence_projection import _graph

pytestmark = pytest.mark.asyncio


def frozen(*, window=64000, deployment=None, workspace=None, provider=None, reserve=2048):
    spec = _spec({})
    profile = spec.model_plan.primary
    metadata = ContextMetadata(
        "deployment",
        profile.model,
        "v1",
        deployment_input_limit=deployment,
        max_input_tokens=provider,
    )
    primary = replace(
        profile,
        max_tokens=reserve,
        capabilities=replace(
            profile.capabilities, max_context_tokens=window, context_metadata=metadata
        ),
    )
    policy = resolve_context_policy(
        {"workspace_input_limit": workspace} if workspace else {},
        [
            {
                "profile_id": str(primary.id),
                "credential_ref": str(primary.provider_credential_id),
                "provider": primary.provider,
                "model": primary.model,
                "max_tokens": reserve,
                "capabilities": {
                    "max_context_tokens": window,
                    "context_metadata": metadata.as_dict(),
                },
            }
        ],
        reserved_output_tokens=reserve,
    )
    spec = replace(
        spec,
        model_plan=replace(spec.model_plan, primary=primary),
        runtime={"context_policy": policy, "context_budget": {"reserved_output_tokens": reserve}},
    )
    assert ContextBudgetPolicy(spec).context_policy == policy
    return spec


async def run_search(spec, strategy, question, *, large_pool=False, output='{"selected_ids":[2]}'):
    ctx, tool, base, provider = fixture(output)
    config = {**tool.retrieval_config, "evidence_set_selector": strategy}
    tool = replace(tool, retrieval_config=config)
    base.reranker = SimpleNamespace()
    pool = base.retrieve_with_trace.return_value
    if large_pool:
        pool = replace(
            pool,
            evidence=tuple(
                replace(pool.evidence[0], chunk_id=f"chunk-{i}", text="证据" * 400)
                for i in range(12)
            ),
        )
        base.retrieve_with_trace.return_value = pool
    graph = _graph()
    graph.context = CONTEXT
    graph.run = SimpleNamespace(agent_version_id=uuid4())
    graph.service.session_factory = _Session
    prepared = SimpleNamespace(prepare_resolved=AsyncMock(return_value=provider))
    graph.service.model_gateway_factory = lambda _: prepared

    async def execute(**kwargs):
        return await search_knowledge(
            replace(ctx, selector_binding=kwargs["selector_binding"]),
            tool,
            kwargs["arguments"],
            _Session,
            retriever=base,
        )

    graph.service.tool_runtime = SimpleNamespace(execute=execute)
    with capture_auxiliary_model_calls(allow_unpriced=True) as ledger:
        result = await graph._execute_published_read(
            {"spec": spec, "tool_definitions": {"search_knowledge": tool}},
            {
                "name": "search_knowledge",
                "arguments": {"query": question, "limit": 2},
                "tool_call_id": "call",
            },
        )
    base.retrieve_with_trace.assert_awaited_once()
    assert prepared.prepare_resolved.await_count == provider.generate_resolved.await_count
    assert len(ledger.records) == provider.generate_resolved.await_count
    return result, pool, provider.generate_resolved


@pytest.mark.parametrize("strategy", ["tier3_adaptive", "per_hop_rerank", "complementary_v1"])
@pytest.mark.parametrize("limits", [{"deployment": 2048}, {"workspace": 1024}, {"provider": 2048}])
async def test_small_frozen_limits_block_each_auxiliary_before_dispatch(strategy, limits):
    result, pool, calls = await run_search(frozen(**limits), strategy, "跨层" * 1200)
    calls.assert_not_awaited()
    assert result["evidence_selection"][0]["status"] == "fallback"
    assert result["evidence_selection"][0]["reason"] == "AGENT_CONTEXT_BUDGET_EXCEEDED"
    assert [r["chunk_id"] for r in result["results"]] == [e.chunk_id for e in pool.evidence[:2]]


async def test_large_candidate_set_falls_back_at_deployment_limit():
    spec = frozen(deployment=4096)
    assert spec.runtime["context_policy"]["input_limit_tokens"] == 3072
    result, pool, calls = await run_search(spec, "complementary_v1", "q", large_pool=True)
    calls.assert_not_awaited()
    assert result["evidence_selection"][0]["status"] == "fallback"
    assert result["evidence_selection"][0]["reason"] == "AGENT_CONTEXT_BUDGET_EXCEEDED"
    assert [r["chunk_id"] for r in result["results"]] == [e.chunk_id for e in pool.evidence[:2]]


async def test_router_fits_but_decomposition_must_reserve_more_output():
    spec = frozen(window=2300, reserve=1000)
    result, pool, calls = await run_search(spec, "tier3_adaptive", "跨层" * 880, output="3")
    calls.assert_awaited_once()
    assert calls.await_args.args[1].primary.max_tokens == 16
    assert result["evidence_selection"][0]["reason"] == "AGENT_CONTEXT_BUDGET_EXCEEDED"
    assert [r["chunk_id"] for r in result["results"]] == [e.chunk_id for e in pool.evidence[:2]]


@pytest.mark.parametrize(
    ("strategy", "output", "tokens"),
    [("tier3_adaptive", "1", 16), ("complementary_v1", '{"selected_ids":[2]}', 256)],
)
async def test_auxiliary_reclaims_unused_main_output_reserve(strategy, output, tokens):
    spec = frozen(window=4096, reserve=3000)
    assert spec.runtime["context_policy"]["input_limit_tokens"] == 72
    result, _, calls = await run_search(spec, strategy, "问题" * 200, output=output)
    calls.assert_awaited_once()
    assert calls.await_args.args[1].primary.max_tokens == tokens
    assert result["evidence_selection"][0]["status"] in {"direct", "selected"}
