"""Opt-in search runs without a selector model, after scoped hydration."""

from dataclasses import replace

import pytest

from packages.agent_runtime.publish import _validate_retrieval_config
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.knowledge.context_selection import select_budgeted_records
from packages.knowledge.contracts import KnowledgeProviderError
from packages.tools.builtins.search_knowledge import search_knowledge
from tests.unit.test_complementary_evidence_set import sources
from tests.unit.test_complementary_search_product import _Session, fixture
from tests.unit.test_entity_links import _pool

QUESTION = "where did the publisher of atlas relocate?"
PROFILE = {
    "evidence_set_selector": "entity_links_v1",
    "final_top_k": 4,
    "candidate_top_k": 10,
    "context_budget_bytes": 8000,
}


def prepare():
    ctx, tool, base, gateway = fixture()
    profile = _validate_retrieval_config(PROFILE)
    rows = _pool(
        [
            ("atlas", "edited by jules winters"),
            ("jules winters", "member of cobalt guild"),
            ("cobalt guild", "contract with river press"),
            ("river press", "relocated to bristol"),
        ]
    )
    evidence = tuple(
        replace(
            sources()[0],
            chunk_id=p.key,
            text=p.body,
            document_id="d" + p.key,
            metadata={"document_name": p.title, "superseded": False},
        )
        for p in rows
    )
    base.retrieve_with_trace.return_value = replace(
        base.retrieve_with_trace.return_value, evidence=evidence
    )
    return ctx, replace(tool, retrieval_config={**tool.retrieval_config, **profile}), base, gateway


@pytest.mark.parametrize(
    "bad",
    [
        {"final_top_k": 5},
        {"candidate_top_k": 4},
        {"candidate_top_k": 21},
        {"context_budget_bytes": None},
        {"evidence_projection": "compact_v1"},
        {"per_hop_complementary": True},
    ],
)
def test_bound_profile(bad):
    with pytest.raises(AgentHubError):
        _validate_retrieval_config({**PROFILE, **bad})


@pytest.mark.asyncio
async def test_local_search_has_one_scoped_pool_no_side_model_and_original_sources():
    ctx, tool, base, gateway = prepare()
    originals = base.retrieve_with_trace.return_value.evidence
    with capture_auxiliary_model_calls(allow_unpriced=False) as ledger:
        result = await search_knowledge(ctx, tool, {"query": QUESTION}, _Session, retriever=base)
    base.retrieve_with_trace.assert_awaited_once()
    context, query = base.retrieve_with_trace.await_args.args
    assert context == ctx.workspace_context and query.validate_entity_pool
    assert query.expected_snapshot_hash and query.final_top_k == query.candidate_top_k == 10
    assert not ledger.records
    gateway.generate_resolved.assert_not_awaited()
    assert [r["chunk_id"] for r in result["results"]] == [
        r.chunk_id for r in (originals[0], *originals[-3:])
    ]
    assert result["evidence_selection"][0]["status"] == "selected"
    assert QUESTION not in repr(result["evidence_selection"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["mismatch", "foreign", "other_base", "duplicate"])
async def test_do_not_return_anything_from_inconsistent_pool(case):
    ctx, tool, base, _ = prepare()
    result = base.retrieve_with_trace.return_value
    e = result.evidence
    if case == "mismatch":
        result = replace(result, trace=replace(result.trace, snapshot_id="outside"))
    elif case == "duplicate":
        result = replace(result, evidence=(*e, e[0]))
    else:
        key = "workspace_id" if case == "foreign" else "knowledge_base_id"
        result = replace(result, evidence=(*e[:-1], replace(e[-1], metadata={key: "outside"})))
    base.retrieve_with_trace.return_value = result
    with pytest.raises(KnowledgeProviderError):
        await search_knowledge(ctx, tool, {"query": QUESTION}, _Session, retriever=base)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["superseded", "budget", "small_request", "oversized_anchor"])
async def test_preserve_original_budget_and_exclude_superseded_promotions(case):
    from dataclasses import asdict

    ctx, tool, base, _ = prepare()
    result = base.retrieve_with_trace.return_value
    rows = list(result.evidence)
    if case == "superseded":
        rows[-1] = replace(rows[-1], metadata={**rows[-1].metadata, "superseded": True})
    if case in ("budget", "oversized_anchor"):
        i = -1 if case == "budget" else 0
        rows[i] = replace(rows[i], locator={"info": "a" * 9000})
    base.retrieve_with_trace.return_value = replace(result, evidence=tuple(rows))
    limit = 2 if case == "small_request" else 4
    actual = await search_knowledge(
        ctx, tool, {"query": QUESTION, "limit": limit}, _Session, retriever=base
    )
    ids = [r["chunk_id"] for r in actual["results"]]
    if case == "superseded":
        assert rows[-1].chunk_id not in ids
    else:
        baseline = select_budgeted_records(
            [asdict(r) for r in rows], max_bytes=8000, max_items=limit
        )
        assert ids == [r["chunk_id"] for r in baseline]
        assert actual["evidence_selection"][0]["status"] == "fallback"
