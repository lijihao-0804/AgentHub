"""Exercise local selection through projection, model admission and history validation."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from packages.agent_runtime.history_evidence import validate_history_evidence
from packages.agent_runtime.publish import _validate_retrieval_config
from packages.agent_runtime.rag_evidence import (
    project_local_records,
    reproject_rag_evidence_payload,
)
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.contracts import AUXILIARY_SELECTORS, LOCAL_EVIDENCE_SELECTORS
from packages.tools.errors import ToolHandlerError
from tests.unit.test_local_entity_search import QUESTION, prepare, search_knowledge
from tests.unit.test_runtime_rag_evidence_projection import (
    _definition,
    _graph,
    _identifiers,
    _observation_state,
    _payload,
    _record,
)


def test_publication_has_no_new_default_or_auxiliary_dispatch():
    assert not _validate_retrieval_config({}).get("evidence_set_selector")
    assert not set(LOCAL_EVIDENCE_SELECTORS).intersection(AUXILIARY_SELECTORS)


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", LOCAL_EVIDENCE_SELECTORS)
@pytest.mark.parametrize("missing", ["tool_run", "knowledge_run"])
async def test_local_permission_gate_precedes_snapshot_and_model(selector, missing):
    ctx, definition, base, gateway = prepare()
    ws = ctx.workspace_context
    ctx = replace(
        ctx, workspace_context=ws.model_copy(update={"permissions": ws.permissions - {missing}})
    )
    definition = replace(
        definition,
        retrieval_config={**definition.retrieval_config, "evidence_set_selector": selector},
    )

    def denied():
        pytest.fail("unauthorized access must precede snapshot lookup")

    with pytest.raises(ToolHandlerError) as exc:
        await search_knowledge(ctx, definition, {"query": QUESTION}, denied, retriever=base)
    assert exc.value.code == "FORBIDDEN"
    base.retrieve_with_trace.assert_not_awaited()
    gateway.generate_resolved.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [None, "entity_links_v1", "anchored_links_v1"])
async def test_local_unicode_anchor_and_default_projection(selector):
    graph = _graph()
    definition = _definition(context_budget_bytes=1000)
    if selector:
        definition = replace(
            definition,
            retrieval_config={**definition.retrieval_config, "evidence_set_selector": selector},
        )
    state = _observation_state(
        graph,
        definition=definition,
        payload=_payload(
            [_record(1, "正文" * 2000), _record(2)], [_identifiers(1), _identifiers(2)]
        ),
    )
    update = await graph.observation(state)
    message = update["messages"][-1]
    view = json.loads(message.content)
    assert view["truncated"]
    assert len(message.content.encode()) <= 1000
    wanted = [] if selector == "anchored_links_v1" else [2]
    assert view["data"]["results"] == [_record(i) for i in wanted]
    assert view["data"]["evidence_refs"] == [_identifiers(i) for i in wanted]


@pytest.mark.parametrize("reason", ["already_seen", "evidence_budget"])
def test_local_empty_reason_is_bounded_and_survives_reprojection(reason):
    source = _payload([], [])
    if reason == "already_seen":
        source["data"]["all_results_already_seen"] = True
    else:
        source["data"]["hint"] = "No unseen passage fit the current evidence budget."
    view = project_local_records(source, 1000, len, byte_limit=1000)
    assert reproject_rag_evidence_payload(view, 1000, len)["empty_reason"] == reason
    assert project_local_records(source, 1000, len, byte_limit=2) is None
    unknown = _payload([], [])
    unknown["data"]["hint"] = "not a trusted status"
    assert "empty_reason" not in project_local_records(unknown, 1000, len)


def test_reverse_dependency_does_not_promote_tail_when_reprojected():
    data = _payload(
        [_record(i, "字" * 60) for i in (1, 3, 2)], [_identifiers(i) for i in (2, 1, 3)]
    )
    view = project_local_records(data, 8000, len, byte_limit=8000, anchored=True)
    assert [r["chunk_id"] for r in view["data"]["evidence_refs"]] == [
        "chunk-1",
        "chunk-3",
        "chunk-2",
    ]
    cost = lambda text: len(text.encode("utf-8"))  # noqa: E731
    narrow = reproject_rag_evidence_payload(view, 1450, cost)
    assert narrow["truncated"]
    assert narrow["data"]["results"] == data["data"]["results"][:1]
    assert narrow["data"]["evidence_refs"] == [_identifiers(1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", LOCAL_EVIDENCE_SELECTORS)
async def test_only_visible_pairs_enter_current_history(selector):
    from packages.agent_runtime.history_rag_projection import align_local_history
    from packages.model_gateway.contracts import ModelMessage

    graph = _graph()
    graph.run = type("Run", (), {"id": uuid4()})()
    definition = _definition()
    definition = replace(
        definition,
        retrieval_config={**definition.retrieval_config, "evidence_set_selector": selector},
    )
    state = _observation_state(
        graph,
        definition=definition,
        payload=_payload([_record(1), _record(2)], [_identifiers(1), _identifiers(2)]),
    )
    state["turn_transcript"] = [ModelMessage("user", "q"), *state["messages"]]
    update = await graph.observation(state)
    before = update["turn_evidence_registry"]
    assert len(before) == 2
    message = update["messages"][-1]
    live = json.loads(message.content)
    for values in live["data"].values():
        values.pop()
    live["truncated"] = True
    history, entries = align_local_history(
        update["turn_transcript"],
        before,
        [replace(message, content=json.dumps(live))],
        run_id=graph.run.id,
    )
    assert len(before) == 2 and len(entries) == 1
    (handle,) = entries
    assert entries[handle] == before[handle]
    assert entries[handle]["reference"] == _identifiers(1)
    ref = _identifiers(1)
    bindings = [
        dict(
            knowledge_base_id=ref["knowledge_base_id"],
            snapshot_id=ref["snapshot_id"],
            snapshot_hash="a" * 64,
        )
    ]
    args = history, entries, bindings, bindings, [], []
    assert validate_history_evidence(*args, {"knowledge_run", "tool_run"}) == entries
    with pytest.raises(AgentHubError):
        validate_history_evidence(*args, {"tool_run"})
    with pytest.raises(AgentHubError):
        validate_history_evidence(
            history, entries, bindings, [], [], [], {"knowledge_run", "tool_run"}
        )
    for malformed in ("null", "[]", "{"):
        invalid, stored = align_local_history(
            update["turn_transcript"],
            before,
            [replace(message, content=malformed)],
            run_id=graph.run.id,
        )
        assert json.loads(invalid[-1].content) == {"truncated": True}
        with pytest.raises(AgentHubError):
            validate_history_evidence(
                invalid, stored, bindings, bindings, [], [], {"knowledge_run", "tool_run"}
            )


@pytest.mark.asyncio
async def test_long_bridge_keeps_baseline_direct_pair_at_both_admission_stages():
    from unittest.mock import patch

    from packages.knowledge import evidence_set_retriever as selection
    from tests.unit.test_complementary_search_product import _Session

    ctx, tool, base, _ = prepare()
    tool = replace(
        tool,
        retrieval_config={**tool.retrieval_config, "evidence_set_selector": "anchored_links_v1"},
    )
    raw = base.retrieve_with_trace.return_value
    rows = list(raw.evidence)
    rows[5] = replace(rows[5], text=rows[5].text + " context" * 120)
    base.retrieve_with_trace.return_value = replace(raw, evidence=tuple(rows))
    args = {"query": QUESTION + " Include draft."}
    with patch.object(selection, "linked_subset", side_effect=lambda q, pool, **kw: pool[:4]):
        original = await search_knowledge(ctx, tool, args, _Session, retriever=base)
    actual = await search_knowledge(ctx, tool, args, _Session, retriever=base)
    assert [r["chunk_id"] for r in actual["results"]] == [rows[i].chunk_id for i in (0, 2, 5, 6)]
    assert actual["anchor_bits"] == 3
    assert original["anchor_bits"] == 0

    async def observe(result):
        graph = _graph()
        state = _observation_state(graph, definition=tool, payload={"data": result})
        update = await graph.observation(state)
        return json.loads(update["messages"][-1].content)

    before, full = await observe(original), await observe(actual)
    assert len(full["data"]["results"]) == 4
    budget = len(json.dumps(before, ensure_ascii=False, separators=(",", ":")).encode())

    def cost(text):
        return len(text.encode())

    assert reproject_rag_evidence_payload(before, budget, cost) == before
    one = project_local_records(
        {"status": "SUCCESS", "data": actual}, 8000, cost, byte_limit=budget, anchored=True
    )
    two = reproject_rag_evidence_payload(full, budget, cost)
    assert one == two and two["truncated"]
    assert "anchor_group" not in two
    for key in ("results", "evidence_refs"):
        assert two["data"][key] == [before["data"][key][i] for i in (0, 2)]
    assert reproject_rag_evidence_payload(two, 8000, cost) == two


def test_anchor_recut_skips_unlocked_prefix_and_rejects_changed_revision():
    # Shuffled reference order must not change which pair is locked.
    result = _payload(
        [_record(1), _record(2, "a" * 1800), _record(3), _record(4)],
        [_identifiers(i) for i in (4, 3, 1, 2)],
    )
    result["data"]["anchor_bits"] = 5
    full = project_local_records(result, 8000, len, anchored=True)
    cut = reproject_rag_evidence_payload(full, 1100, len)
    assert cut["data"]["results"] == [_record(1), _record(3)]
    assert cut["data"]["evidence_refs"] == [_identifiers(1), _identifiers(3)]
    for marker in (0, -1, 2, 17, "5", 5.0, False):
        assert reproject_rag_evidence_payload({**full, "anchor_group": marker}, 1100, len) is None
    for key in ("snapshot_id", "document_revision_id"):
        changed = json.loads(json.dumps(full))
        changed["data"]["evidence_refs"][2][key] = "changed"
        assert reproject_rag_evidence_payload(changed, 1100, len) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["workspace_id", "knowledge_base_id", "snapshot_id"])
async def test_foreign_bridge_rejected_before_anchor_selection(field):
    from packages.knowledge.contracts import KnowledgeProviderError
    from tests.unit.test_complementary_search_product import _Session

    ctx, tool, base, _ = prepare()
    tool = replace(
        tool,
        retrieval_config={**tool.retrieval_config, "evidence_set_selector": "anchored_links_v1"},
    )
    pool = base.retrieve_with_trace.return_value
    rows = list(pool.evidence)
    rows[5] = replace(rows[5], metadata={**rows[5].metadata, field: "foreign"})
    base.retrieve_with_trace.return_value = replace(pool, evidence=tuple(rows))
    with pytest.raises(KnowledgeProviderError):
        await search_knowledge(ctx, tool, {"query": QUESTION}, _Session, retriever=base)
