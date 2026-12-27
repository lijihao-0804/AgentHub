"""Synthetic PostgreSQL retention checks. No external index or model."""

import json
from datetime import date
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRunRetentionArchive
from packages.knowledge.lifecycle_inventory import lifecycle_inventory
from packages.knowledge.models import Document, DocumentChunk, DocumentRevision, IngestionJob
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_gc import VectorIdentity, VectorPage, collect_page
from packages.wiki.models import WikiCompilation
from tests.integration.test_convergence_lifecycle import (
    _published,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]


def _index(chunk):
    point = VectorIdentity(
        str(chunk.workspace_id),
        str(chunk.knowledge_base_id),
        str(chunk.document_id),
        str(chunk.document_revision_id),
        chunk.chunk_id,
        deterministic_point_id(chunk.chunk_id),
    )
    index = Mock(collection_name="preview")
    index.gc_page.return_value = VectorPage(1, (point,), None)
    return index


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["agent_run_retention_archives", "wiki_compilations"])
async def test_review27_team4_new_historical_reference_protects_both_reports(db_factory, source):
    base, _, _ = await _published(db_factory)
    ws, kb = base["workspace_id"], base["knowledge_base_id"]
    async with db_factory() as session:
        chunk = (
            await session.scalars(
                select(DocumentChunk)
                .join(DocumentRevision, DocumentRevision.id == DocumentChunk.document_revision_id)
                .where(DocumentChunk.workspace_id == ws, DocumentRevision.revision_number == 2)
            )
        ).one()
    index = _index(chunk)
    before = await collect_page(db_factory, index, ws)
    assert before.candidates == 1 and before.digest
    blocked = await collect_page(db_factory, index, ws, approval=before.digest)
    assert blocked.status == "apply_disabled" and blocked.submitted == 0
    async with db_factory.begin() as session:
        if source == "agent_run_retention_archives":
            session.add(
                AgentRunRetentionArchive(
                    workspace_id=ws,
                    run_id=uuid4(),
                    source_table="run_steps",
                    payload={
                        "private_note": [{"revision": chunk.document_revision_id.hex.upper()}]
                    },
                )
            )
        else:
            session.add(
                WikiCompilation(
                    workspace_id=ws,
                    knowledge_base_id=kb,
                    source_snapshot_id=base["snapshot_id"],
                    source_snapshot_hash=base["snapshot"].content_hash,
                    identity_hash=uuid4().hex * 2,
                    compiler_spec={"private_note": [{"source_chunk": chunk.chunk_id}]},
                    requested_by=str(base["user_id"]),
                )
            )
    after = await collect_page(db_factory, index, ws, approval=before.digest)
    assert after.status == "stale" and after.candidates == after.submitted == 0
    index.delete_gc_points.assert_not_called()
    report = await lifecycle_inventory(
        db_factory, workspace_id=ws, principal=base["context"].organization.principal
    )
    revision = next(row for row in report["revisions"] if row["revision_number"] == 2)
    assert revision["reference_sources"] == [source]
    assert revision["retention"] == "protected" and not revision["cleanup_allowed"]
    assert "private_note" not in json.dumps(report)


@pytest.mark.asyncio
async def test_review27_team4_failed_batch_counts_only_observed_points(db_factory):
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
            lifecycle_status="RETIRED",
        )
        session.add(revision)
        await session.flush()
        session.add(
            IngestionJob(
                workspace_id=ws,
                knowledge_base_id=kb,
                document_revision_id=revision.id,
                status="FAILED",
                stage="INDEXING",
            )
        )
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
    preview = await collect_page(db_factory, index, ws)
    assert preview.status == "dry_run" and preview.failed_ingestion_points == 1
    assert preview.candidates == preview.submitted == 0 and preview.digest is None
    inventory = await lifecycle_inventory(
        db_factory, workspace_id=ws, principal=base["context"].organization.principal
    )
    failed = next(row for row in inventory["revisions"] if row["revision_number"] == 4)
    assert failed["chunk_count"] == 2 and not failed["cleanup_allowed"]
    assert {"failed_ingestion", "index_write_unconfirmed"} <= set(failed["retention_reasons"])
    index.delete_gc_points.assert_not_called()


@pytest.mark.asyncio
async def test_review27_team4_inventory_detects_metadata_drift_without_rehashing_snapshot(
    db_factory,
):
    base, _, old = await _published(db_factory)
    ws = base["workspace_id"]

    async def inventory():
        return await lifecycle_inventory(
            db_factory, workspace_id=ws, principal=base["context"].organization.principal
        )

    baseline = await inventory()
    async with db_factory.begin() as session:
        doc_id = (await session.get(DocumentRevision, old)).document_id
        doc = await session.get(Document, doc_id)
        doc.effective_date = date(2026, 1, 2)
    dated = await inventory()
    async with db_factory.begin() as session:
        new = Document(workspace_id=ws, knowledge_base_id=base["knowledge_base_id"], name="other")
        session.add(new)
        await session.flush()
        doc = await session.get(Document, doc_id)
        doc.superseded_by_document_id = new.id
    replaced = await inventory()
    assert baseline["snapshots"] == dated["snapshots"] == replaced["snapshots"]
    snapshots = (baseline, dated, replaced)
    assert len({report["inventory_hash"] for report in snapshots}) == 3
    assert len({report["revisions"][0]["document_lifecycle_hash"] for report in snapshots}) == 3
    assert "2026-01-02" not in json.dumps(dated)
