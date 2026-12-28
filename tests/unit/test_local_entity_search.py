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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("remaining", "seen", "budget", "expected"),
    [(0, 0, 2, "empty"), (0, 3, 2, "seen"), (5, 1, 2, "budget"),
     (2, 3, 2, "budget"), (5, 0, 2, "budget"), (5, 1, 8000, "results")],
)
async def test_entity_page_reason(remaining, seen, budget, expected):
    ctx, tool, base, _ = prepare()
    tool = replace(tool, retrieval_config={**tool.retrieval_config, "context_budget_bytes": budget})
    pool = base.retrieve_with_trace.return_value
    stage = replace(pool.trace.rerank, metadata={"excluded_match_count": seen})
    base.retrieve_with_trace.return_value = replace(
        pool, evidence=pool.evidence[:remaining], trace=replace(pool.trace, rerank=stage)
    )
    args = {"query": QUESTION, "exclude_chunk_ids": [f"past{i}" for i in range(seen)]}
    result = await search_knowledge(ctx, tool, args, _Session, retriever=base)
    assert result.get("already_seen_count", 0) == seen
    assert bool(result["results"]) == bool(result["evidence_refs"]) == (expected == "results")
    assert result.get("all_results_already_seen", False) is (expected == "seen")
    assert ("budget" in result.get("hint", "")) == (expected == "budget")
    base.retrieve_with_trace.assert_awaited_once()


@pytest.mark.asyncio
async def test_entity_page_budget_miss_in_another_snapshot():
    from tests.unit.test_search_knowledge_agentic import _setup

    ctx, tool, factory, base, kb_a, _ = _setup(seen_chunk_ids=frozenset({"past"}))
    tool = replace(
        tool, retrieval_config={**tool.retrieval_config, **PROFILE, "context_budget_bytes": 2}
    )
    original = base.retrieve_with_trace

    async def page(context, query):
        result = await original(context, query)
        if query.knowledge_base_id != kb_a:
            return result
        stage = replace(result.trace.rerank, metadata={"excluded_match_count": 1})
        return replace(result, evidence=(), trace=replace(result.trace, rerank=stage))

    base.retrieve_with_trace = page
    out = await search_knowledge(ctx, tool, {"query": QUESTION}, factory, retriever=base)
    assert out["results"] == out["evidence_refs"] == []
    assert out["already_seen_count"] == 1
    assert "all_results_already_seen" not in out
    assert "budget" in out["hint"]


ANCHOR = "anchored_links_v1"


@pytest.mark.parametrize(
    "bad",
    [
        {"context_budget_bytes": None},
        {"candidate_top_k": 4},
        {"candidate_top_k": 21},
        {"final_top_k": 3},
        {"evidence_projection": "compact_v1"},
        {"per_hop_complementary": True},
    ],
)
def test_anchor_reuses_local_profile(bad):
    with pytest.raises(AgentHubError):
        _validate_retrieval_config({**PROFILE, "evidence_set_selector": ANCHOR, **bad})


def _proposal(q, titles, bodies, indices, *, fits=lambda _: True, stale=None):
    from packages.knowledge.entity_links import anchored_subset

    pool = tuple(
        replace(
            sources()[0],
            chunk_id=str(i),
            text=bodies.get(i, "background"),
            metadata={"document_name": title, "superseded": i == stale},
        )
        for i, title in enumerate(titles)
    )
    result = anchored_subset(q, pool, tuple(pool[i] for i in indices), fits=fits)
    assert all(any(item is r for r in pool) for item in result)
    return [int(r.chunk_id) for r in result]


def test_anchor_protects_direct_and_rechecks_merged_cost():
    titles = ["Root", "Old", "Map", "Iris Star", "Ruby Point", "Cape", "Lake"]
    links = {0: "Ruby Point", 4: "Cape", 5: "Lake"}
    args = ("About iris star", titles, links, (0, 4, 5, 6))
    assert _proposal(*args) == [0, 3, 4, 5]
    assert _proposal(*args, fits=lambda _: False) == [0, 1, 2, 3]
    assert _proposal(*args, stale=4) == [0, 1, 2, 3]
    assert _proposal("About Iris Starlight", *args[1:]) == [0, 4, 5, 6]


def test_anchor_keeps_ties_and_rejects_disconnected_promotions():
    names = ["Root", "Dawn", "Rose", "Fig", "Ruby", "Oak", "Lake"]
    assert _proposal("", names, {0: "Dawn and Ruby"}, (0, 2, 3, 4)) == [0, 1, 2, 3]
    # Ruby is reachable but Oak and Lake only cite each other.
    assert _proposal("", names, {0: "Ruby", 5: "Lake", 6: "Oak"}, (0, 4, 5, 6)) == [0, 1, 2, 3]
    assert _proposal("", names, {0: "Ruby"}, (0, 1, 2, 4)) == [0, 1, 2, 4]


def test_anchor_combination_rejects_long_locator_and_tries_next_reachable_subset():
    # B and C each fit. Combining the locked document with Ruby does not.
    from dataclasses import asdict

    from packages.knowledge.entity_links import anchored_subset

    rows = tuple(
        replace(
            sources()[0],
            chunk_id=str(i),
            text="Ruby Oak Lake" if i == 0 else "background",
            locator={"locator": "字" * 1000 if i in (3, 4) else ""},
            metadata={"document_name": title},
        )
        for i, title in enumerate(("Root", "Old", "Map", "Iris", "Ruby", "Oak", "Lake"))
    )
    linked = (rows[0], *rows[4:])

    def fits(items):
        return len(
            select_budgeted_records([asdict(i) for i in items], max_bytes=5000, max_items=4)
        ) == 4

    assert fits(rows[:4]) and fits(linked) and not fits((rows[0], *rows[3:6]))
    result = anchored_subset("Iris", rows, linked, fits=fits)
    assert result == (rows[0], rows[3], rows[5], rows[6])


def test_anchor_short_names_and_ambiguous_stems():
    names = ["Root", "Old", "Map", "ABC (port)", "Beach", "Cape", "Lake"]
    links = {0: "Beach", 4: "Cape", 5: "Lake"}
    assert _proposal("ABC", names, links, (0, 4, 5, 6)) == [0, 3, 4, 5]
    assert _proposal("abc", names, links, (0, 4, 5, 6)) == [0, 4, 5, 6]
    assert _proposal("ABC", names + ["ABC (ship)"], links, (0, 4, 5, 6)) == [0, 4, 5, 6]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["DENSE", "HYBRID", "HYBRID_RERANK"])
@pytest.mark.parametrize("case", ["gain", "direct", "oversize", "empty", "foreign", "withdrawn"])
async def test_anchor_real_tool_gate(mode, case):
    from dataclasses import asdict

    ctx, tool, base, gateway = prepare()
    profile = _validate_retrieval_config(
        {**PROFILE, "evidence_set_selector": ANCHOR, "retrieval_strategy": mode}
    )
    tool = replace(tool, retrieval_config={**tool.retrieval_config, **profile})
    result = base.retrieve_with_trace.return_value
    rows = list(result.evidence)
    if case == "oversize":
        rows[0] = replace(rows[0], locator={"pad": "字" * 8000})
    if case == "empty":
        rows = []
    if case == "foreign":
        rows[-1] = replace(rows[-1], metadata={"workspace_id": "other"})
    base.retrieve_with_trace.return_value = replace(result, evidence=tuple(rows))
    if case == "withdrawn":
        base.retrieve_with_trace.side_effect = KnowledgeProviderError(
            "KNOWLEDGE_EVIDENCE_WITHDRAWN", "Unavailable"
        )
    args = {"query": QUESTION if case != "direct" else QUESTION + " Include draft."}
    if case in {"foreign", "withdrawn"}:
        with pytest.raises(KnowledgeProviderError):
            await search_knowledge(ctx, tool, args, _Session, retriever=base)
        gateway.generate_resolved.assert_not_awaited()
        return
    with capture_auxiliary_model_calls(allow_unpriced=False) as ledger:
        result = await search_knowledge(ctx, tool, args, _Session, retriever=base)
    assert not ledger.records
    gateway.generate_resolved.assert_not_awaited()
    base.retrieve_with_trace.assert_awaited_once()
    _, query = base.retrieve_with_trace.await_args.args
    assert query.validate_entity_pool and query.strategy.value == mode
    receipt, = result["evidence_selection"]
    assert receipt["selector"] == ANCHOR
    ids = [r["chunk_id"] for r in result["results"]]
    if case == "gain":
        assert ids == [rows[i].chunk_id for i in (0, 5, 6, 7)]
        assert receipt["status"] == "selected"
    elif case == "direct":
        assert ids == [rows[i].chunk_id for i in (0, 2, 5, 6)]
    else:
        expected = select_budgeted_records([asdict(r) for r in rows], max_bytes=8000, max_items=4)
        assert ids == [r["chunk_id"] for r in expected]
        assert receipt["status"] == "fallback"


@pytest.mark.parametrize(
    ("question", "citation", "code", "expected"),
    [
        ("请查《入港细则》", "参见《北码头》", "V.2", [0, 3, 4, 5]),
        ("请查《入港细则》", "向北码头报告", "V.2", [0, 1, 2, 3]),
        ("status?", "节点：北码头。", "V.2", [0, 4, 5, 6]),
        ("status?", "节点：北码头。", "v.2", [0, 1, 2, 3]),
    ],
)
def test_anchor_domain_boundaries(question, citation, code, expected):
    titles = ["Root", "Old", "Map", "入港细则", "北码头", "V.2", "Gate Log"]
    links = {0: citation, 4: f"见 {code}。", 5: "gate log"}
    assert _proposal(question, titles, links, (0, 4, 5, 6)) == expected
