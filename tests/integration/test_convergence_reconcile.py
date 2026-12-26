"""Mixed expired leases through the worker entry point and a private broker."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, update

from apps.worker.tasks import knowledge as worker
from packages.core.config.settings import get_settings
from packages.knowledge.ingestion import claim_ingestion_job
from packages.knowledge.models import DocumentChunk, DocumentRevision, IngestionJob
from tests.integration.test_m3b_worker import (
    FailingQueue,
    _create_pending_job,
    _wait_for_indexed,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]


@pytest.mark.asyncio
async def test_mixed_expired_claims_recover_without_replaying_exhausted_jobs(
    db_factory, monkeypatch, caplog
):
    root = Path(os.environ["AGENTHUB_BLOB_ROOT"])
    settings = get_settings().model_copy(
        update={
            "knowledge_ingestion_enqueue_grace_seconds": 0,
            "knowledge_ingestion_max_attempts": 2,
            "knowledge_reconciliation_batch_size": 2,
        }
    )
    dead, failed_revision = await _create_pending_job(db_factory, root)
    retry, ready_revision = await _create_pending_job(db_factory, root)
    old = datetime.now(UTC) - timedelta(days=7)
    async with db_factory() as session:
        for job_id, attempts in ((dead, 2), (retry, 1)):
            await session.execute(
                update(IngestionJob)
                .where(IngestionJob.id == job_id)
                .values(
                    status="PROCESSING",
                    attempt_count=attempts,
                    lease_token="old",
                    lease_expires_at=old,
                    updated_at=old,
                )
            )
        await session.commit()

    with monkeypatch.context() as patch:
        patch.setattr(worker, "CeleryIngestionQueue", lambda app: FailingQueue())
        await worker._reconcile_knowledge_ingestion(settings, session_factory=db_factory)
    counts = {
        record.message: record.count
        for record in caplog.records
        if record.message.startswith("knowledge_ingestion_recovery_")
    }
    assert counts == {
        "knowledge_ingestion_recovery_exhausted": 1,
        "knowledge_ingestion_recovery_pending": 1,
    }
    async with db_factory() as session:
        assert (await session.get(IngestionJob, dead)).last_error_code == "MAX_ATTEMPTS_EXCEEDED"
        assert (await session.get(IngestionJob, retry)).status == "PENDING"

    await worker._reconcile_knowledge_ingestion(settings, session_factory=db_factory)
    await _wait_for_indexed(db_factory, retry)
    await worker._reconcile_knowledge_ingestion(settings, session_factory=db_factory)
    for job_id, revision, state, count in (
        (dead, failed_revision, "FAILED", 0),
        (retry, ready_revision, "SUCCEEDED", 1),
    ):
        async with db_factory() as session:
            assert (
                await claim_ingestion_job(
                    session, job_id=job_id, lease_seconds=30, settings=settings
                )
                is None
            )
            job = await session.get(IngestionJob, job_id)
            assert job.status == state and job.attempt_count == 2
            assert job.lease_token is job.lease_expires_at is None
            if not count:
                assert (await session.get(DocumentRevision, revision)).ingestion_status == "FAILED"
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(DocumentChunk)
                    .where(DocumentChunk.document_revision_id == revision)
                )
                == count
            )
