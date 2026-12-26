"""Synthetic Wiki read boundaries. No application, provider or persistent database."""

import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.agent_runtime.adapters.langgraph.checkpoint import checkpoint_config
from packages.agent_runtime.wiki_history_evidence import validate_wiki_history_evidence
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.knowledge.snapshots import KnowledgeSnapshotService, _content_hash
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from packages.observability.cited_chunks import cited_chunk_refs
from packages.wiki.query import query_wiki
from packages.wiki.service import WikiService
from tests.unit.test_wiki_history_evidence import _case
from tests.unit.test_wiki_query import _page, _setup, _StubSession

pytestmark = pytest.mark.asyncio


async def test_unavailable_claim_cannot_leave_text_in_page():
    page = _page(title="Retention synthetic-private", quote="synthetic-private")
    page["markdown"] = "synthetic-private"
    context, kb, publication, snapshot, service = _setup(pages=[page])
    result = await query_wiki(
        _StubSession([]),
        context,
        kb,
        publication,
        snapshot,
        "Retention synthetic-private",
        mode="WIKI",
        service=service,
    )
    assert result["insufficient_evidence"]
    assert "synthetic-private" not in str(result)


@pytest.mark.parametrize("field", ["content_hash", "source_snapshot_hash"])
async def test_debug_binding_requires_both_hashes(field):
    context, kb, publication, snapshot, service = _setup()
    setattr(service.validate_binding.return_value, field, None)
    raw = AsyncMock()
    raw.retrieve.return_value = []
    with pytest.raises(AgentHubError):
        await query_wiki(
            _StubSession([]),
            context,
            kb,
            publication,
            snapshot,
            "test",
            mode="RAG",
            service=service,
            raw_retriever=raw,
        )
    raw.retrieve.assert_not_awaited()


@pytest.mark.parametrize("mode", ["AUTO", "HYBRID", "RAG"])
async def test_retrieval_uses_bound_digest_and_explicit_exclusions(mode):
    context, kb, publication, snapshot, service = _setup()
    service.validate_binding.return_value.compiler_spec = {"excluded_revision_ids": [str(uuid4())]}
    session = AsyncMock()
    session.scalars.return_value = ["excluded-chunk"]
    raw = AsyncMock()
    raw.retrieve.return_value = []
    await query_wiki(
        session,
        context,
        kb,
        publication,
        snapshot,
        "test",
        mode=mode,
        service=service,
        raw_retriever=raw,
        require_current=False,
    )
    query = raw.retrieve.await_args.args[1]
    assert query.expected_snapshot_hash == "a" * 64
    assert query.excluded_chunk_ids == ("excluded-chunk",)


@pytest.mark.parametrize("status", ["READY", "PUBLISHED"])
async def test_missing_page_hash_does_not_bypass_page_checks(status):
    service = WikiService()
    service.get = AsyncMock(return_value=SimpleNamespace(status=status, content_hash=None))
    service.sources = AsyncMock(return_value=[])
    service._page_rows = AsyncMock(
        return_value=[{"page_key": "test", "markdown": "private", "claims": [], "relations": []}]
    )
    service._chunks = AsyncMock(return_value=[])
    context = SimpleNamespace(permissions={"knowledge_edit", "knowledge_run"}, user_id="test")
    with pytest.raises(AgentHubError):
        await service.pages(None, context, uuid4(), uuid4())
    issues = await service.lint(None, context, uuid4(), uuid4())
    assert {"code": "CONTENT_HASH_MISMATCH", "severity": "error"} in issues


async def test_current_read_rejects_supersession_but_pinned_read_preserves_source(monkeypatch):
    revision = SimpleNamespace(
        id=uuid4(), document_id=uuid4(), lifecycle_status="ACTIVE", ingestion_status="READY"
    )
    row = SimpleNamespace(
        workspace_id=uuid4(),
        knowledge_base_id=uuid4(),
        source_snapshot_id=uuid4(),
        source_snapshot_hash="a" * 64,
        compiler_spec={},
    )
    monkeypatch.setattr(
        KnowledgeSnapshotService,
        "resolve_snapshot",
        AsyncMock(return_value=SimpleNamespace(content_hash=row.source_snapshot_hash)),
    )
    monkeypatch.setattr(
        KnowledgeSnapshotService, "_current_revisions", AsyncMock(return_value=[revision])
    )
    session = AsyncMock()
    session.scalars.side_effect = [[revision.id], [], [revision]] * 2
    session.scalar.return_value = revision.document_id
    service = WikiService()
    context = SimpleNamespace(permissions={"knowledge_run"}, user_id="test")
    assert await service.sources(session, context, row, require_current=False) == [revision]
    with pytest.raises(AgentHubError) as stale:
        await service.sources(session, context, row, require_current=True)
    assert stale.value.code == "WIKI_STALE"


async def test_history_rechecks_revocation_even_with_resolved_publication():
    case = _case()
    publication = case["resolved_publication"]
    workspace = uuid4()
    context = SimpleNamespace(
        permissions=case["permissions"], workspace_id=str(workspace), user_id="test"
    )
    key = (
        workspace,
        publication.knowledge_base_id,
        publication.publication_id,
        publication.publication_hash,
    )
    record = case["record"]
    revision = UUID(record["document_revision_id"])
    document = UUID(record["document_id"])
    ids = (workspace.hex, publication.knowledge_base_id.hex, revision.hex)
    engine = create_engine("sqlite:///:memory:")
    with Session(engine) as db:
        sql = db.connection().exec_driver_sql
        sql(
            "CREATE TABLE document_chunks (workspace_id,knowledge_base_id,document_revision_id,"
            "id,document_id,chunk_id,ordinal,normalized_content_hash,text,locator,created_at)"
        )
        sql(
            "CREATE TABLE wiki_source_revocations "
            "(workspace_id,knowledge_base_id,document_revision_id)"
        )
        sql(
            "CREATE TABLE document_revisions (workspace_id,knowledge_base_id,id,"
            "document_id,lifecycle_status,ingestion_status)"
        )
        sql(
            "INSERT INTO document_revisions VALUES (?,?,?,?,'RETIRED','READY')",
            (*ids, document.hex),
        )
        sql(
            "INSERT INTO document_chunks VALUES (?,?,?,?,?,?,0,?,?,?,NULL)",
            (
                *ids,
                uuid4().hex,
                document.hex,
                record["chunk_id"],
                hashlib.sha256(record["quote"].encode()).hexdigest(),
                record["quote"],
                json.dumps(record["locator"]),
            ),
        )
        session = SimpleNamespace(scalars=AsyncMock(side_effect=db.scalars))

        async def recover():
            return await validate_wiki_history_evidence(
                session,
                context,
                workspace_id=workspace,
                messages=case["messages"],
                registry=case["registry"],
                source_knowledge_snapshots=(),
                current_knowledge_snapshots=(),
                source_wiki_publications=case["source_wiki"],
                current_wiki_publications=case["current_wiki"],
                permissions=case["permissions"],
                publication_cache={key: publication},
            )

        context.permissions = {"tool_run"}
        with pytest.raises(AgentHubError) as denied:
            await recover()
        assert denied.value.status_code == 403
        session.scalars.assert_not_awaited()
        context.permissions = case["permissions"]
        assert await recover() == case["registry"]
        sql("UPDATE document_revisions SET lifecycle_status='DELETED'")
        with pytest.raises(AgentHubError):
            await recover()
        sql("UPDATE document_revisions SET lifecycle_status='RETIRED'")
        sql("INSERT INTO wiki_source_revocations VALUES (?,?,?)", ids)
        with pytest.raises(AgentHubError) as revoked:
            await recover()
        assert revoked.value.code == "HISTORY_EVIDENCE_INVALID"
    engine.dispose()


async def test_locator_rejects_changed_membership_even_when_cited_member_remains():
    ws, kb, snap, doc, rev = [uuid4() for _ in range(5)]
    digest = _content_hash(kb, [(doc, rev)])
    ref = dict(
        knowledge_base_id=str(kb),
        snapshot_id=str(snap),
        document_revision_id=str(rev),
        chunk_id="chunk",
    )
    binding = dict(knowledge_base_id=str(kb), snapshot_id=str(snap), snapshot_hash=digest)
    plan = assemble_evidence_plan(
        [{**ref, "document_id": str(doc), "snippet": "test"}],
        [ref],
        budget=2048,
        estimator=len,
        citation_prefix="R00001E",
    )
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        agent_version_id=uuid4(),
        status="SUCCEEDED",
        thread_turn_id=uuid4(),
        final_output="[R00001E1]",
        effective_knowledge_snapshots=[binding],
    )
    context = SimpleNamespace(
        workspace_id=str(ws),
        permissions={"agent_run", "workspace_read", "tool_run", "knowledge_run"},
    )
    state = dict(
        run_id=str(run.id),
        agent_version_id=str(run.agent_version_id),
        final_output=run.final_output,
        effective_knowledge_snapshots=[binding],
        rag_evidence_registry=plan.registry,
        messages=[
            ModelMessage("assistant", tool_calls=(ModelToolCall("search_knowledge", {}, "call"),)),
            ModelMessage(
                "tool", json.dumps(plan.payload), name="search_knowledge", tool_call_id="call"
            ),
            ModelMessage("assistant", run.final_output),
        ],
    )

    @asynccontextmanager
    async def checkpointer():
        yield SimpleNamespace(
            aget_tuple=AsyncMock(
                return_value=SimpleNamespace(
                    config=checkpoint_config(ws, run.id, checkpoint_id="final"),
                    checkpoint={"id": "final", "channel_values": state},
                )
            )
        )

    adapter = SimpleNamespace(checkpointer=checkpointer, config_for_run=checkpoint_config)
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(
        id=snap,
        workspace_id=ws,
        knowledge_base_id=kb,
        content_hash=digest,
        snapshot_schema_version=1,
        created_at=None,
    )
    members = [(doc, rev)]
    session.execute.side_effect = lambda stmt: (
        members if len(stmt.selected_columns) == 2 else [(kb, snap, rev, "chunk")]
    )
    assert await cited_chunk_refs(session, context, run, adapter) == [{"handle": "R00001E1", **ref}]
    members.append((uuid4(), uuid4()))
    assert await cited_chunk_refs(session, context, run, adapter) == []
