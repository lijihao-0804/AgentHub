"""Check authority changes between recall, hydration and final delivery."""

from dataclasses import replace

import pytest
from sqlalchemy import update

from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.contracts import RetrievalQuery, RetrievalStrategy, VectorSearchHit
from packages.knowledge.models import DocumentRevision, RevisionLifecycleStatus
from packages.knowledge.retrieval import HybridKnowledgeRetriever
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.wiki.service import WikiService
from tests.integration.test_wiki_lifecycle import db_factory, pytestmark
from tests.support.wiki import seed_wiki

__all__ = ["db_factory", "pytestmark"]


@pytest.mark.asyncio
async def test_frozen_membership_does_not_override_current_source_access(db_factory, monkeypatch):
    context, kb, _, revisions = await seed_wiki(db_factory)
    snapshots = KnowledgeSnapshotService()
    async with db_factory() as session:
        pin = await snapshots.create_current_snapshot(session, context, kb)
        items = (await snapshots.preview_chunks(session, context, kb, pin.snapshot_id))["items"]
        await session.execute(
            update(DocumentRevision)
            .where(DocumentRevision.id == revisions[1])
            .values(lifecycle_status=RevisionLifecycleStatus.RETIRED)
        )
        await session.commit()
    assert len(items) == 2
    calls = []

    class CachedIndex:
        def embed_query(self, text):
            return (1.0,)

        def dense_search(self, vector, *, scope, limit):
            calls.append(scope.document_revision_ids)
            # Simulate a vector index that still contains both old records.
            return tuple(
                VectorSearchHit(str(i), 0.8, {"chunk_id": item["chunk_id"]})
                for i, item in enumerate(items)
            )

    index = CachedIndex()
    reader = HybridKnowledgeRetriever(
        session_factory=db_factory,
        dense_embedder=index,
        sparse_encoder=None,
        vector_index=index,
        reranker=None,
    )
    query = RetrievalQuery(
        text="Retention",
        knowledge_base_id=str(kb),
        knowledge_snapshot_id=str(pin.snapshot_id),
        expected_snapshot_hash=pin.content_hash,
        strategy=RetrievalStrategy.DENSE,
    )
    result = await reader.retrieve_with_trace(context, query)
    assert {e.document_revision_id for e in result.evidence} == set(map(str, revisions))
    load = reader._load_chunks

    async def revoke_after_load(*args, **kwargs):
        result = await load(*args, **kwargs)
        if not kwargs.get("ids_only"):
            async with db_factory() as other:
                await WikiService().revoke_source(other, context, kb, revisions[0])
        return result

    with monkeypatch.context() as m:
        m.setattr(reader, "_load_chunks", revoke_after_load)
        with pytest.raises(AgentHubError) as exc:
            await reader.retrieve_with_trace(context, query)
    assert (exc.value.code, exc.value.status_code) == ("KNOWLEDGE_EVIDENCE_WITHDRAWN", 403)
    for digest in (None, pin.content_hash):
        result = await reader.retrieve_with_trace(
            context, replace(query, expected_snapshot_hash=digest)
        )
        assert calls[-1] == (str(revisions[1]),)
        assert [e.document_revision_id for e in result.evidence] == [str(revisions[1])]
    async with db_factory() as session:
        await WikiService().revoke_source(session, context, kb, revisions[1])
    count = len(calls)
    assert not (await reader.retrieve_with_trace(context, query)).evidence
    assert len(calls) == count
