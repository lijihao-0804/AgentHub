"""Bind operator review to the existing explicit ingestion retry, never to delete."""

from uuid import uuid4

import pytest

from packages.knowledge.lifecycle_inventory import lifecycle_inventory
from packages.knowledge.models import DocumentChunk, DocumentRevision, IngestionJob
from packages.knowledge.services import KnowledgeService
from packages.knowledge.vector_gc import collect_page
from tests.integration.test_convergence_lifecycle import (
    _published,
    db_factory,
    migrated_database,
    pytestmark,
)
from tests.integration.test_m3c_indexing import RecordingQueue
from tests.integration.test_review27_team4_vector_gc import _index

__all__ = ["db_factory", "migrated_database", "pytestmark"]


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["latest", "newer", "retired", "unknown"])
async def test_protected_failed_batches_have_a_bounded_review_path(db_factory, condition):
    base, _, old = await _published(db_factory)
    ws, kb = base["workspace_id"], base["knowledge_base_id"]
    async with db_factory.begin() as session:
        doc = (await session.get(DocumentRevision, old)).document_id
        common = dict(workspace_id=ws, knowledge_base_id=kb, document_id=doc)
        revision = DocumentRevision(
            **common,
            revision_number=4,
            original_filename="failed.txt",
            blob_key=f"test/{uuid4()}",
            media_type="text/plain",
            file_size=2,
            ingestion_status="FAILED",
            lifecycle_status="RETIRED" if condition == "retired" else "ACTIVE",
        )
        session.add(revision)
        if condition == "newer":
            session.add(
                DocumentRevision(
                    **common,
                    revision_number=5,
                    original_filename="pending.txt",
                    blob_key=f"test/{uuid4()}",
                    media_type="text/plain",
                    file_size=2,
                    ingestion_status="PENDING",
                    lifecycle_status="ACTIVE",
                )
            )
        await session.flush()
        job = IngestionJob(
            workspace_id=ws,
            knowledge_base_id=kb,
            document_revision_id=revision.id,
            status="FAILED",
            stage="INDEXING",
            last_error_code="UNKNOWN_OUTCOME" if condition == "unknown" else "INDEX_FAILED",
        )
        session.add(job)
        chunks = [
            DocumentChunk(
                **common,
                document_revision_id=revision.id,
                chunk_id=uuid4().hex * 2,
                ordinal=i,
                text="x",
                normalized_content_hash="a" * 64,
            )
            for i in range(2)
        ]
        session.add_all(chunks)
    index = _index(chunks[0])
    result = await collect_page(db_factory, index, ws)
    assert result.candidates == result.submitted == 0 and not result.apply_enabled
    assert result.failed_ingestion_points == len(result.recovery) == 1
    inventory = await lifecycle_inventory(
        db_factory, workspace_id=ws, principal=base["context"].organization.principal
    )
    item = next(
        r
        for r in inventory["revisions"]
        if r.get("recovery_key") == result.recovery[0].revision_key
    )
    assert item["revision_id"] == str(revision.id) and item["chunk_count"] == 2
    assert not item["cleanup_allowed"]
    index.delete_gc_points.assert_not_called()
    if condition != "latest":
        assert result.recovery[0].action == "retain_for_reconciliation"
        return
    assert result.recovery[0].action == "review_latest_retry"
    # Separate explicit user operation. Only the recording queue sees the job.
    queue = RecordingQueue()
    editor = base["context"].model_copy(update={"permissions": frozenset({"knowledge_edit"})})
    async with db_factory() as session:
        _, retried, pending = await KnowledgeService().retry_document_ingestion(
            session, context=editor, knowledge_base_id=kb, document_id=doc, queue=queue
        )
    assert retried.id == revision.id and pending.id == job.id and queue.job_ids == [job.id]
    assert retried.ingestion_status == pending.status == "PENDING"
    after = await collect_page(db_factory, index, ws)
    assert not after.recovery and after.candidates == after.submitted == 0
    index.delete_gc_points.assert_not_called()
