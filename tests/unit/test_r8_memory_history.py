"""Legacy model replay must not bypass evidence authorization."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from packages.agent_runtime.context.default_history import DEFAULT_SOURCES, seal_sources
from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    thread_history_search_definition,
)
from packages.agent_runtime.work_layer import ThreadConversation, ThreadTurnContext
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.threads.context import SqlAlchemyThreadContextProvider
from tests.unit.test_arch_context_authorization import _case
from tests.unit.test_review_history_rag_projection import _legacy, _read, _stored
from tests.unit.test_runtime_rag_evidence_projection import _graph


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["permission", "binding", "missing_registry", "zero_hits"])
async def test_legacy_and_search_filter_only_unverifiable_evidence(fault):
    payload, binding = _legacy()
    if fault == "zero_hits":
        payload["data"] = {"results": [], "evidence_refs": []}
    source, run = _stored(payload, binding, None if fault == "missing_registry" else {})
    run.final_output = "private answer"
    run.thread_history_transcript["messages"][-1]["content"] = run.final_output
    plain = SimpleNamespace(
        id=uuid4(),
        thread_history_transcript=None,
        thread_history_evidence_registry=None,
        effective_knowledge_snapshots=[binding],
    )
    turns = (
        ThreadTurnContext(
            "q", "private answer", run_id=run.id, artifact_refs=("private artifact",)
        ),
        ThreadTurnContext("ordinary", "plain answer", run_id=plain.id),
    )
    hits = tuple(
        SimpleNamespace(
            run_id=t.run_id,
            sequence=i,
            user_input=t.user_input,
            final_output=t.final_output,
            matched_terms=("answer",),
        )
        for i, t in enumerate(turns, 1)
    )
    graph = _graph()
    ws, actor = uuid4(), uuid4()
    graph.run = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        created_by=actor,
        thread_id=uuid4(),
        agent_version_id=uuid4(),
        effective_knowledge_snapshots=[] if fault == "binding" else [binding],
    )
    graph.context = SimpleNamespace(
        workspace_id=str(ws),
        user_id=str(actor),
        permissions={"workspace_read", "agent_run", "tool_run"}
        | ({"knowledge_run"} if fault == "binding" else set()),
    )
    session = AsyncMock()
    session.__aenter__.return_value.execute.return_value = [(source, run), (None, plain)]
    graph.service.session_factory = lambda: session
    graph.service.thread_context_max_turns = 10
    provider = SqlAlchemyThreadContextProvider(graph.service.session_factory)
    provider.conversation = AsyncMock(
        return_value=ThreadConversation(turns=turns, turns_available=2)
    )
    provider.search = AsyncMock(return_value=hits)
    graph.service.thread_context_provider = provider
    state = dict(
        run_id=str(graph.run.id),
        agent_version_id=str(graph.run.agent_version_id),
        runtime={"memory": {"thread_history_search": True}},
        tool_definitions={THREAD_HISTORY_SEARCH: thread_history_search_definition()},
    )
    messages, metadata = await graph._thread_history(ws)
    result = await graph._search_thread_history({"query": "answer"}, workspace_id=ws, state=state)
    expected = 2 if fault == "zero_hits" else 1
    assert metadata["turns_included"] == result.data["match_count"] == expected
    assert messages[-1].content == result.data["turns"][-1]["final_output"] == "plain answer"
    assert ("private" in str(messages)) == (expected == 2)
    assert ("private" in str(result.data)) == (expected == 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["alias", "duplicate", "missing", "drift", "valid"])
async def test_sealed_reference_only_history_uses_full_snapshot_proof(monkeypatch, fault):
    graph, _, prior, _, session, _ = _case()
    graph.context.permissions.add("knowledge_run")
    payload, binding = _legacy()
    graph.run.effective_knowledge_snapshots = [dict(binding)]
    turn, run = _stored(payload, binding, {})
    if fault == "alias":
        binding["snapshot_content_hash"] = "b" * 64
    elif fault == "duplicate":
        run.effective_knowledge_snapshots.append(dict(binding, snapshot_id=str(uuid4())))
    elif fault == "missing":
        del binding["snapshot_hash"]
    ref = payload["data"]["evidence_refs"][0]
    run.thread_history_transcript = None
    run.thread_history_evidence_registry = seal_sources(
        run, turn.id, turn.user_input, {DEFAULT_SOURCES: {"refs": [ref]}}
    )
    plain = SimpleNamespace(
        id=prior.run_id, thread_history_transcript=None, thread_history_evidence_registry=None
    )
    graph.service.thread_context_provider = SqlAlchemyThreadContextProvider(
        graph.service.session_factory
    )
    key = tuple(UUID(ref[k]) for k in ("knowledge_base_id", "snapshot_id", "document_revision_id"))
    session.execute.side_effect = [
        [(turn, run), (None, plain)],
        [(*key, ref["chunk_id"], uuid4(), "source", "ACTIVE", False, {})],
    ]
    session.scalar.return_value = None if fault == "drift" else graph.run.id
    resolve = AsyncMock(return_value=SimpleNamespace(content_hash="a" * 64))
    monkeypatch.setattr(KnowledgeSnapshotService, "resolve_snapshot", resolve)
    inherited = {}
    allowed = await graph._authorized_source_ids(
        [run.id, plain.id], workspace_id=graph.run.workspace_id, dependencies=inherited
    )
    assert plain.id in allowed
    assert (run.id in allowed) == (fault == "valid")
    assert inherited == ({DEFAULT_SOURCES: {"refs": [ref]}} if fault == "valid" else {})
    assert resolve.await_count == int(fault == "valid")


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed_only", [True, False])
@pytest.mark.parametrize(
    "fault", ["revoked", "deleted", "drift", "retired", "retired_revoked", "valid"]
)
async def test_dispatch_checks_current_turn_even_after_tool_eviction(
    monkeypatch, fault, sealed_only
):
    graph, state, _, _, session, _ = _case()
    graph.context.permissions.add("knowledge_run")
    payload, binding = _legacy()
    turn = _read(*_stored(payload, binding, {}))
    graph.run.effective_knowledge_snapshots = [binding]
    graph.run.effective_wiki_publications = []
    graph._verify_history_checkpoint_binding = AsyncMock()
    graph._frozen_thread_history = AsyncMock(
        return_value=SimpleNamespace(turns=(), source_manifest=SimpleNamespace(selected_sources=()))
    )
    ref = payload["data"]["evidence_refs"][0]
    if sealed_only:
        state["turn_evidence_registry"] = {DEFAULT_SOURCES: {"refs": [ref]}}
    else:
        state["runtime"]["history_policy"] = "deterministic_history_v1"
        state.update(
            turn_transcript=turn.messages[:-1], turn_evidence_registry=turn.evidence_registry
        )
    record = payload["data"]["results"][0]
    key = tuple(UUID(ref[k]) for k in ("knowledge_base_id", "snapshot_id", "document_revision_id"))
    session.scalar.return_value = None if fault == "drift" else graph.run.id
    status = "DELETED" if fault == "deleted" else "ACTIVE"
    if fault.startswith("retired"):
        status = "RETIRED"
    session.execute.return_value = [
        (
            *key,
            ref["chunk_id"],
            record["document_id"],
            record["snippet"],
            status,
            fault in {"revoked", "retired_revoked"},
            {},
        )
    ]
    monkeypatch.setattr(
        KnowledgeSnapshotService,
        "resolve_snapshot",
        AsyncMock(return_value=SimpleNamespace(content_hash=binding["snapshot_hash"])),
    )
    if fault in {"valid", "retired"}:
        await graph._recheck_model_context(state)
        session.execute.assert_awaited_once()
        sql = str(session.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
        assert "document_revisions.ingestion_status" in sql
        assert "documents.superseded_by_document_id" in sql
        assert "wiki_source_revocations" in sql
    else:
        with pytest.raises(AgentHubError) as error:
            await graph._recheck_model_context(state)
        expected = "AGENT_HISTORY_SNAPSHOT_INVALID" if fault == "drift" else "FORBIDDEN"
        assert error.value.code == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["name", "date", "superseded", "conflict", "valid"])
async def test_same_revision_metadata_must_match_the_authoritative_document(monkeypatch, fault):
    graph, _, _, _, session, _ = _case()
    graph.context.permissions.add("knowledge_run")
    payload, binding = _legacy()
    graph.run.effective_knowledge_snapshots = [binding]
    ref = payload["data"]["evidence_refs"][0]
    record = payload["data"]["results"][0]
    record.update(document_name="source", effective_date=None, superseded=False)
    first = _read(*_stored(payload, binding, {}))
    turns = [first]
    if fault == "conflict":
        record["superseded"] = True
        turns.append(_read(*_stored(payload, binding, {})))
    key = tuple(UUID(ref[k]) for k in ("knowledge_base_id", "snapshot_id", "document_revision_id"))
    session.scalar.return_value = graph.run.id
    session.execute.return_value = [
        (
            *key,
            ref["chunk_id"],
            record["document_id"],
            record["snippet"],
            "ACTIVE",
            False,
            {},
            "renamed" if fault == "name" else "source",
            date(2026, 1, 1) if fault == "date" else None,
            uuid4() if fault == "superseded" else None,
        )
    ]
    monkeypatch.setattr(
        KnowledgeSnapshotService,
        "resolve_snapshot",
        AsyncMock(return_value=SimpleNamespace(content_hash=binding["snapshot_hash"])),
    )
    check = graph._history_evidence_registry(
        ThreadConversation(turns=tuple(turns)), workspace_id=graph.run.workspace_id
    )
    if fault == "valid":
        assert await check == first.evidence_registry
    else:
        with pytest.raises(AgentHubError) as error:
            await check
        assert error.value.code == "AGENT_HISTORY_SNAPSHOT_INVALID"
