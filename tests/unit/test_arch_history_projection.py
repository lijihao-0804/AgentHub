"""History source proofs for model input, independent of user-facing history reads."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    thread_history_search_definition,
)
from packages.agent_runtime.work_layer import (
    ThreadConversation,
    ThreadHistorySourceIntegrityError,
    ThreadTurnContext,
)
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.knowledge.evidence_records import evidence_record, evidence_reference
from packages.threads.context import SqlAlchemyThreadContextProvider
from tests.unit.test_review_history_rag_projection import _legacy, _read, _stored
from tests.unit.test_runtime_rag_evidence_projection import _graph
from tests.unit.test_selected_delivery_integration import evidence


def test_projection_detaches_original_position_authority_and_visible_text():
    locator = {"type": "slide", "slide": 2, "block_index": 5, "private": {"path": "hidden"}}
    item = evidence("chunk", locator, "完整引文")
    record = evidence_record(item, snapshot_id="snapshot")
    reference = evidence_reference(item, snapshot_id="snapshot", knowledge_base_id="kb")
    plan = assemble_evidence_plan([record], [reference], budget=2000, estimator=len)
    assert plan.payload["results"] == [
        {
            "id": "E1",
            "snippet": item.text,
            "document_name": None,
            "effective_date": None,
            "superseded": False,
            "locator": {"type": "slide", "slide": 2, "block_index": 5},
        }
    ]
    locator["private"]["path"] = "changed"
    assert record["locator"]["private"]["path"] == "hidden"
    record["locator"]["slide"] = 9
    reference["knowledge_base_id"] = "other"
    entry = plan.registry["E1"]
    assert entry["record"]["locator"]["slide"] == 2
    assert entry["reference"]["knowledge_base_id"] == "kb"
    assert entry["record"]["chunk_id"] == entry["reference"]["chunk_id"] == item.chunk_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["lost_name", "missing_results", "orphan_ref", "error_data", "unknown_format"]
)
async def test_damaged_registered_exchange_cannot_become_plain_history(fault):
    payload, binding = _legacy()
    if fault == "missing_results":
        del payload["data"]["results"]
    elif fault == "orphan_ref":
        payload["data"]["results"] = []
    elif fault == "error_data":
        payload = {"status": "ERROR", "trust": "UNTRUSTED", "data": payload["data"]}
    elif fault == "unknown_format":
        payload["evidence_format"] = "invalid"
    turn, run = _stored(payload, binding, {})
    if fault == "lost_name":
        del run.thread_history_transcript["messages"][2]["name"]
    with pytest.raises(ThreadHistorySourceIntegrityError):
        _read(turn, run)
    session = AsyncMock()
    session.execute.return_value = [(turn, run)]
    sources = await SqlAlchemyThreadContextProvider.model_evidence_sources(
        session, workspace_id=uuid4(), thread_id=uuid4(), run_ids=[run.id]
    )
    assert run.id not in sources


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["revoked", "changed_binding"])
async def test_all_model_paths_recheck_current_authority(fault):
    payload, binding = _legacy()
    turn, run = _stored(payload, binding, {})
    history = _read(turn, run)
    ws, actor = uuid4(), uuid4()
    graph = _graph()
    graph.run = SimpleNamespace(
        id=uuid4(),
        thread_id=uuid4(),
        agent_version_id=uuid4(),
        workspace_id=ws,
        created_by=actor,
        effective_knowledge_snapshots=[binding],
    )
    graph.context = SimpleNamespace(
        workspace_id=str(ws),
        user_id=str(actor),
        permissions={"workspace_read", "agent_run", "tool_run", "knowledge_run"},
    )
    if fault == "revoked":
        graph.context.permissions.remove("knowledge_run")
    else:
        graph.run.effective_knowledge_snapshots = [dict(binding, snapshot_hash="b" * 64)]
    session = AsyncMock()
    session.__aenter__.return_value.execute.return_value = [(turn, run)]
    graph.service.session_factory = lambda: session
    provider = SqlAlchemyThreadContextProvider(graph.service.session_factory)
    graph.service.thread_context_provider = provider
    graph.service.thread_context_max_turns = 1
    pair = ThreadTurnContext("q", "a", run_id=run.id, artifact_refs=("private",))
    provider.conversation = AsyncMock(
        return_value=ThreadConversation(turns=(pair,), turns_available=1)
    )
    provider.search = AsyncMock(
        return_value=(
            SimpleNamespace(
                run_id=run.id, user_input="q", final_output="a", sequence=1, matched_terms=("a",)
            ),
        )
    )
    with pytest.raises(AgentHubError) as denied:
        await graph._history_evidence_registry(
            ThreadConversation(turns=(history,)), workspace_id=ws
        )
    assert denied.value.code in {"FORBIDDEN", "AGENT_HISTORY_CONTEXT_INSUFFICIENT"}
    messages, metadata = await graph._thread_history(ws)
    assert not messages and metadata["turns_included"] == 0
    result = await graph._search_thread_history(
        {"query": "answer"},
        workspace_id=ws,
        state={
            "run_id": str(graph.run.id),
            "agent_version_id": str(graph.run.agent_version_id),
            "runtime": {"memory": {"thread_history_search": True}},
            "tool_definitions": {THREAD_HISTORY_SEARCH: thread_history_search_definition()},
        },
    )
    assert result.data["turns"] == [] and result.data["match_count"] == 0
    assert "private" not in json.dumps(result.data)


def test_shared_citation_cannot_mix_authorities_for_one_source():
    payload, _ = _legacy()
    (record,) = payload["data"]["results"]
    (reference,) = payload["data"]["evidence_refs"]
    records = [record, dict(record, snippet="another claim")]
    options = dict(budget=5000, estimator=len, allow_shared_references=True)
    assert assemble_evidence_plan(records, [reference, reference], **options) is not None
    foreign = dict(reference, knowledge_base_id=str(uuid4()))
    assert assemble_evidence_plan(records, [reference, foreign], **options) is None


@pytest.mark.asyncio
async def test_unmarked_legacy_answer_has_no_provable_delivery_but_orphan_registry_is_denied():
    payload, binding = _legacy()
    turn, old = _stored(payload, binding, None)
    old.thread_history_transcript = None
    orphan = SimpleNamespace(**vars(old))
    orphan.id = uuid4()
    orphan.thread_history_evidence_registry = {"E1": {"record": {}, "reference": {}}}
    session = AsyncMock()
    session.execute.return_value = [(turn, old), (turn, orphan)]
    sources = await SqlAlchemyThreadContextProvider.model_evidence_sources(
        session, workspace_id=uuid4(), thread_id=uuid4(), run_ids=[old.id, orphan.id]
    )
    assert sources == {old.id: None}
    with pytest.raises(ThreadHistorySourceIntegrityError):
        _read(turn, old)


def test_history_proof_does_not_share_mutable_bindings_with_persisted_run():
    payload, binding = _legacy()
    turn, run = _stored(payload, binding, {})
    source = _read(turn, run)
    source.source_knowledge_snapshots[0]["snapshot_id"] = "changed"
    assert _read(turn, run).source_knowledge_snapshots[0]["snapshot_id"] != "changed"
