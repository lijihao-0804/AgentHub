"""Two-turn ThreadService capture and reauthorization through builtin search."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.history_evidence import validate_history_evidence
from packages.agent_runtime.history_transcript import transcript_from_payload
from packages.agent_runtime.models import AgentRun, AgentVersion, RunStep, ToolRevision
from packages.agent_runtime.runtime_service import AgentRunService
from packages.agent_runtime.spec_fields import pinned_snapshot_fields
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.database import create_database
from packages.evaluation.thread_adapter import ThreadProtection
from packages.knowledge.contracts import (
    RetrievalResult,
    RetrievalTrace,
    RetrievalTraceStage,
    RetrievedEvidence,
)
from packages.knowledge.models import Document, DocumentChunk, DocumentRevision
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.memory.contracts import MemoryCandidate
from packages.memory.store import SqlAlchemyMemoryStore
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.threads.service import ThreadService
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime
from packages.wiki.service import WikiService
from tests.integration.test_context_policy_m2 import _create_knowledge_base
from tests.integration.test_history_transcript_capture_m3 import TEST_DATABASE_URL, _seed
from tests.integration.test_thread_history_m3 import _async_database_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated DB required"),
]


@pytest_asyncio.fixture
async def factory():
    engine, session_factory = create_database(_async_database_url(TEST_DATABASE_URL))
    try:
        yield session_factory
    finally:
        await engine.dispose()


async def _html_evidence(session, kb):
    document = Document(workspace_id=kb.workspace_id, knowledge_base_id=kb.id, name="extra.html")
    session.add(document)
    await session.flush()
    revision = DocumentRevision(
        workspace_id=kb.workspace_id,
        knowledge_base_id=kb.id,
        document_id=document.id,
        revision_number=1,
        original_filename=document.name,
        blob_key=f"history/{uuid4().hex}",
        media_type="text/html",
        file_size=64,
        ingestion_status="READY",
        lifecycle_status="ACTIVE",
    )
    session.add(revision)
    await session.flush()
    chunk = DocumentChunk(
        chunk_id=f"html-{uuid4().hex}",
        workspace_id=kb.workspace_id,
        knowledge_base_id=kb.id,
        document_id=document.id,
        document_revision_id=revision.id,
        ordinal=0,
        normalized_content_hash="1" * 64,
        text="second source from HTML",
        locator={"type": "html", "block_index": 2},
    )
    session.add(chunk)
    await session.flush()
    return RetrievedEvidence(
        document_id=str(document.id),
        document_revision_id=str(revision.id),
        chunk_id=chunk.chunk_id,
        source="synthetic",
        locator=chunk.locator,
        text=chunk.text,
        retrieval_score=0.8,
        rerank_score=0.8,
        metadata={"ordinal": 0, "document_name": document.name},
    )


async def _rag_case(factory, mode="compact_v1", *, mixed=False, literal=None):
    base = await _seed(factory, private_memory=mixed)
    context = base["context"].model_copy(
        update={"permissions": base["context"].permissions | frozenset({"knowledge_run"})}
    )
    async with factory() as session:
        knowledge = await _create_knowledge_base(
            session, workspace_id=base["workspace_id"], label=uuid4().hex
        )
        kb, revision, document = (
            knowledge["knowledge_base"],
            knowledge["revision"],
            knowledge["document"],
        )
        chunk_id = f"history-rag-{uuid4().hex}"
        session.add(
            DocumentChunk(
                chunk_id=chunk_id,
                workspace_id=base["workspace_id"],
                knowledge_base_id=kb.id,
                document_id=document.id,
                document_revision_id=revision.id,
                ordinal=0,
                normalized_content_hash="0" * 64,
                text=literal or "source evidence",
                locator={},
            )
        )
        extra = await _html_evidence(session, kb) if mixed else None
        snapshot = await KnowledgeSnapshotService().create_current_snapshot(session, context, kb.id)
        version = await session.scalar(
            select(AgentVersion).where(AgentVersion.id == base["version_id"])
        )
        resolved = deepcopy(version.resolved_spec)
        entry = resolved["tools"][0]
        tool = await session.scalar(
            select(ToolRevision).where(ToolRevision.id == UUID(entry["tool_revision_id"]))
        )
        tool_spec = deepcopy(tool.spec)
        tool_spec["identity"] = "search_knowledge"
        tool_spec["input_schema"] = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        }
        tool.spec = tool_spec
        tool.spec_hash = canonical_json_hash(tool_spec)
        entry["tool_spec_hash"] = tool.spec_hash
        retrieval = resolved["retrieval"]
        if mode != "default":
            retrieval["context_budget_bytes"] = 4_000
        if mode == "compact_v1":
            retrieval["evidence_projection"] = mode
        elif mode == "onyx_v1":
            retrieval.update(evidence_set_selector=mode, candidate_top_k=10, final_top_k=5)
        else:
            assert mode == "default"
        resolved["retrieval"]["knowledge_bindings"] = [
            {
                "knowledge_base_id": str(kb.id),
                "binding_mode": "PINNED",
                "snapshot_id": str(snapshot.snapshot_id),
                "snapshot_hash": snapshot.content_hash,
            }
        ]
        # This fixture replaces the published binding. Keep the legacy tool
        # projection identical to the publisher's immutable snapshot view.
        retrieval.update(pinned_snapshot_fields(retrieval["knowledge_bindings"]))
        version.resolved_spec = resolved
        version.resolved_spec_hash = canonical_json_hash(resolved)
        await session.commit()

    ref = {
        "knowledge_base_id": str(kb.id),
        "snapshot_id": str(snapshot.snapshot_id),
        "document_revision_id": str(revision.id),
        "chunk_id": chunk_id,
    }
    evidence = [
        RetrievedEvidence(
            document_id=str(document.id),
            document_revision_id=str(revision.id),
            chunk_id=chunk_id,
            source="synthetic",
            locator={},
            text=literal or "source evidence",
            retrieval_score=1.0,
            rerank_score=1.0,
            metadata={"ordinal": 0, "document_name": document.name},
        )
    ]
    if extra:
        evidence.append(extra)
    queries, selections = [], []

    class Retriever:
        async def retrieve_with_trace(self, context, query):
            queries.append(query)
            stage = RetrievalTraceStage(0, ())
            trace = RetrievalTrace(query.knowledge_snapshot_id, stage, stage, stage, stage, 0)
            return RetrievalResult(tuple(evidence), trace)

    class Selector:
        async def select_sections(self, context, query, sections):
            selections.append(sections)
            return (0,)

    class Gateway:
        def __init__(self):
            self.requests = []
            self.deliveries = []

        async def generate_resolved(self, context, plan, request):
            self.requests.append(request)
            if len(self.requests) in {1, 3}:
                return ModelResponse(
                    content="",
                    provider="fake",
                    model="fake",
                    tool_calls=(ModelToolCall("search_knowledge", {"query": "q"}, "call-1"),),
                )
            if len(self.requests) in {2, 4}:
                tools = [json.loads(m.content) for m in request.messages if m.role == "tool"]
                self.deliveries.append(tools[-1])
                citation = tools[0].get("results", [{}])[0].get("id")
                answer = f"Answer [{citation}]" if citation else "Answer from source"
                if literal and citation:
                    answer = f"航库.载重=81kg [{citation}]"
                return ModelResponse(content=answer, provider="fake", model="fake")
            return ModelResponse(content="continued", provider="fake", model="fake")

    gateway = Gateway()
    service = AgentRunService(
        factory,
        model_gateway_factory=lambda session: gateway,
        tool_runtime=ToolRuntime(
            session_factory=factory,
            registry=ToolRegistry(retriever=Retriever(), section_selector=Selector()),
        ),
        thread_context_provider=SqlAlchemyThreadContextProvider(factory),
        **run_policies(),
    )
    threads = ThreadService(factory, run_service=service, thread_protection=ThreadProtection())
    thread = await threads.create_thread(
        context, agent_id=base["agent_id"], title="historical evidence"
    )
    return SimpleNamespace(
        factory=factory,
        base=base,
        context=context,
        gateway=gateway,
        service=service,
        threads=threads,
        thread=thread,
        ref=ref,
        evidence=evidence,
        queries=queries,
        selections=selections,
        kb=kb,
        revision=revision,
        document=document,
        snapshot=snapshot,
    )


async def _submit(case, question, *, context=None):
    turn = await case.threads.submit_turn(
        context or case.context, case.thread.id, user_input=question
    )
    async with case.factory() as session:
        return await session.get(AgentRun, turn.run_id)


async def _two_turns(case):
    first = await _submit(case, "What is in the source?")
    assert first.status == "SUCCEEDED", first.failure_code
    second = await _submit(case, "What did it say?")
    assert second.status == "SUCCEEDED", second.failure_code
    assert len(case.gateway.requests) == 4
    return first, second


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "compact_v1", "onyx_v1"])
async def test_rag_evidence_is_replayed_with_current_snapshot_and_permission(factory, mode):
    case = await _rag_case(factory, mode)
    first, second = await _two_turns(case)
    assert len(case.queries) == 2
    assert len(case.selections) == (2 if mode == "onyx_v1" else 0)
    handles = []
    for run, delivery in zip((first, second), case.gateway.deliveries, strict=True):
        transcript = transcript_from_payload(run.thread_history_transcript)
        verified = validate_history_evidence(
            transcript.messages,
            run.thread_history_evidence_registry,
            run.effective_knowledge_snapshots,
            second.effective_knowledge_snapshots,
            [],
            [],
            case.context.permissions,
        )
        (handle,) = verified
        handles.append(handle)
        assert verified[handle]["reference"] == case.ref
        assert verified[handle]["record"]["snippet"] == "source evidence"
        if mode == "compact_v1":
            assert delivery["evidence_format"] == "rag_view_v1"
            assert delivery["results"][0]["id"] == handle
        else:
            assert delivery["evidence_format"] == "rag_records_v1"
            assert delivery["data"]["evidence_refs"] == [case.ref]
    assert handles[0] != handles[1]
    assert second.final_output == f"Answer [{handles[0]}]"
    for request in case.gateway.requests[2:]:
        historical = next(message for message in request.messages if message.role == "tool")
        view = json.loads(historical.content)
        assert view["evidence_format"] == "rag_view_v1"
        assert view["results"][0]["id"] == handles[0]
        assert view["results"][0]["snippet"] == "source evidence"
        assert all(value not in historical.content for value in case.ref.values())
    restricted = case.context.model_copy(
        update={"permissions": case.context.permissions - {"knowledge_run"}}
    )
    denied = await _submit(case, "repeat", context=restricted)
    assert denied.status == "FAILED" and denied.failure_code == "FORBIDDEN"
    assert len(case.gateway.requests) == 4 and len(case.queries) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "compact_v1", "onyx_v1"])
@pytest.mark.parametrize(
    "revocation", ["revoked", "deleted", "superseded", "missing_hash", "drift", "conflict"]
)
async def test_document_revocation_blocks_history_before_model(
    factory, mode, revocation, monkeypatch
):
    case = await _rag_case(factory, mode)
    first = await _submit(case, "What is in the source?")
    assert first.status == "SUCCEEDED" and first.thread_history_evidence_registry
    planned = []

    def unexpected_budget(**kwargs):
        planned.append(True)
        pytest.fail("unverified history reached the budget planner")

    monkeypatch.setattr(
        "packages.agent_runtime.runtime_graph_preparation.plan_history_view", unexpected_budget
    )
    async with factory() as session:
        if revocation == "revoked":
            editor = case.context.model_copy(
                update={"permissions": case.context.permissions | {"knowledge_edit"}}
            )
            await WikiService().revoke_source(session, editor, case.kb.id, case.revision.id)
        elif revocation == "deleted":
            revision = await session.get(DocumentRevision, case.revision.id)
            revision.lifecycle_status = "DELETED"
            await session.commit()
        elif revocation == "superseded":
            document = await session.get(Document, case.document.id)
            successor = Document(
                workspace_id=document.workspace_id, knowledge_base_id=case.kb.id, name="v2"
            )
            session.add(successor)
            await session.flush()
            document.superseded_by_document_id = successor.id
            await session.commit()
        else:
            source = await session.get(AgentRun, first.id)
            binding = dict(source.effective_knowledge_snapshots[0])
            if revocation == "missing_hash":
                del binding["snapshot_hash"]
            elif revocation == "conflict":
                binding["snapshot_content_hash"] = "f" * 64
            else:
                binding["snapshot_hash"] = "f" * 64
            source.effective_knowledge_snapshots = [binding]
            await session.commit()
    denied = await _submit(case, "repeat")
    expected = {
        "revoked": "FORBIDDEN",
        "deleted": "FORBIDDEN",
        "superseded": "AGENT_HISTORY_SNAPSHOT_INVALID",
    }
    assert denied.status == "FAILED"
    assert denied.failure_code == expected.get(revocation, "AGENT_HISTORY_CONTEXT_INSUFFICIENT")
    assert not planned and not denied.thread_history_evidence_registry
    assert denied.final_output is None
    assert len(case.gateway.requests) == 2 and len(case.queries) == 1
    assert len(case.selections) == int(mode == "onyx_v1")


@pytest.mark.asyncio
async def test_two_turn_mixed_sources_with_private_memory(factory):
    case = await _rag_case(factory, mixed=True)
    store = SqlAlchemyMemoryStore(factory)
    case.service.memory_selector = store
    note = "I prefer brief source summaries."
    marker = "sk-L2SyntheticMarker123456789"
    (memory_id,) = await store.record(
        workspace_id=case.base["workspace_id"],
        agent_id=case.base["agent_id"],
        owner_user_id=UUID(case.context.user_id),
        thread_id=case.thread.id,
        source_run_id=None,
        candidates=(
            MemoryCandidate(note, "PREFERENCE"),
            MemoryCandidate("I like charts.", "PREFERENCE", evidence=marker),
        ),
    )
    first, second = await _two_turns(case)
    for run, delivery in zip((first, second), case.gateway.deliveries, strict=True):
        assert run.effective_memory_snapshot["memory_ids"] == [str(memory_id)]
        assert marker not in json.dumps(run.thread_history_transcript)
        assert run.physical_read_count == 1
        registry = run.thread_history_evidence_registry
        text, html = delivery["results"]
        assert html["locator"] == {"type": "html", "block_index": 2}
        assert registry[text["id"]]["reference"] == case.ref
        assert registry[html["id"]]["reference"]["chunk_id"] == case.evidence[1].chunk_id
    for request in case.gateway.requests:
        assert marker not in str(request.messages)
        (message,) = [m for m in request.messages if note in (m.content or "")]
        assert json.loads(message.content)["trust"] == "UNTRUSTED"
    previous = next(m for m in case.gateway.requests[2].messages if m.role == "tool")
    assert json.loads(previous.content)["results"] == case.gateway.deliveries[0]["results"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "compact_v1", "onyx_v1"])
async def test_delivery_shadow_observes_actual_run_without_rewriting_it(factory, mode):
    case = await _rag_case(factory, mode, literal="航库.载重=18kg")
    run = await _submit(case, "航库.载重?")
    assert run.status == "SUCCEEDED"
    assert len(case.gateway.requests) == 2
    async with factory() as session:
        projections = (
            await session.scalars(
                select(RunStep.safe_metadata).where(
                    RunStep.agent_run_id == run.id, RunStep.kind == "MODEL"
                )
            )
        ).all()
    rows = [meta["rag_delivery"] for meta in projections if "rag_delivery" in meta]
    assert len(rows) == 1
    observation = rows[0]
    assert observation["delivered"] == observation["before_budget"] == 1
    if mode == "compact_v1":
        assert "81kg" in run.final_output
        assert observation["citations"] == 1 and observation["fields"] == 1, observation
        assert observation["wrong_value"] == 1 and observation["supported"] == 0, observation
    for marker in ("航库", "18kg", "81kg", str(case.snapshot.snapshot_id)):
        assert marker not in json.dumps(observation, ensure_ascii=False)
