"""PostgreSQL interleavings for manual ingestion retries and revision publication."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.util import await_only

from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.ingestion import (
    claim_ingestion_job,
    fail_ingestion_job,
    finalize_ingestion_ready,
)
from packages.knowledge.models import (
    Document,
    DocumentRevision,
    IngestionJob,
    IngestionJobStatus,
    IngestionStage,
    KnowledgeSnapshotItem,
    RevisionIngestionStatus,
    RevisionLifecycleStatus,
)
from packages.knowledge.services import KnowledgeService
from packages.knowledge.snapshots import KnowledgeSnapshotService
from tests.integration.test_m3c_indexing import RecordingQueue
from tests.integration.test_m3f_snapshot import TEST_DATABASE_URL, _context, _seed_bundle
from tests.integration.test_m3f_snapshot import db_factory as db_factory
from tests.integration.test_m3f_snapshot import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Set AGENTHUB_TEST_DATABASE_URL"),
]

_BLOCKED = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:waiter))")


async def _claim_revision(factory, bundle, number):
    async with factory() as session:
        revision = DocumentRevision(
            workspace_id=bundle.workspace_id,
            knowledge_base_id=bundle.knowledge_base_id,
            document_id=bundle.document_id,
            revision_number=number,
            original_filename="source.txt",
            blob_key=f"review/{uuid4().hex}",
            media_type="text/plain",
            file_size=10,
            ingestion_status=RevisionIngestionStatus.PENDING,
        )
        session.add(revision)
        await session.flush()
        job = IngestionJob(
            workspace_id=bundle.workspace_id,
            knowledge_base_id=bundle.knowledge_base_id,
            document_revision_id=revision.id,
            status=IngestionJobStatus.PENDING,
            stage=IngestionStage.INDEXING,
        )
        session.add(job)
        await session.commit()
    async with factory() as session:
        claim = await claim_ingestion_job(session, job_id=job.id, lease_seconds=60)
        assert claim is not None
        return claim


async def _assert_latest(session, bundle, expected):
    snapshot = await KnowledgeSnapshotService().create_current_snapshot(
        session, _context(bundle), bundle.knowledge_base_id
    )
    items = await session.scalars(
        select(KnowledgeSnapshotItem.document_revision_id).where(
            KnowledgeSnapshotItem.snapshot_id == snapshot.snapshot_id
        )
    )
    assert items.all() == [expected]


@pytest.mark.parametrize("complete", [False, True], ids=["claimed", "completed"])
async def test_late_retry_cannot_reset_worker(db_factory, complete):
    bundle = await _seed_bundle(db_factory)
    failed = await _claim_revision(db_factory, bundle, 2)
    async with db_factory() as session:
        assert await fail_ingestion_job(
            session, claim=failed, error_code="INDEX_FAILED", safe_message="Index failed"
        )

    queue = RecordingQueue()
    context = _context(bundle).model_copy(update={"permissions": frozenset({"knowledge_edit"})})

    async def retry(session):
        return await KnowledgeService().retry_document_ingestion(
            session,
            context=context,
            knowledge_base_id=bundle.knowledge_base_id,
            document_id=bundle.document_id,
            queue=queue,
        )

    paused, resume = asyncio.Event(), asyncio.Event()

    def before_write(conn, cursor, statement, parameters, execution_context, executemany):
        # Old code has already read both FAILED rows at its first UPDATE.
        # A locking reader must pause *before* its lock, or it would block the winner.
        sql = statement.upper()
        if not paused.is_set() and (" FOR " in sql or sql.startswith("UPDATE ")):
            paused.set()
            await_only(resume.wait())

    async with asyncio.timeout(10), db_factory() as late:
        connection = await late.connection()
        waiter = await connection.scalar(text("SELECT pg_backend_pid()"))
        event.listen(connection.sync_connection, "before_cursor_execute", before_write)
        async with asyncio.TaskGroup() as group:

            async def delayed_retry():
                try:
                    await retry(late)
                except AgentHubError as exc:
                    return exc
                return None

            loser = group.create_task(delayed_retry())
            await paused.wait()
            async with db_factory() as winner:
                await retry(winner)
            assert queue.job_ids == [failed.id]
            async with db_factory() as worker:
                claim = await claim_ingestion_job(worker, job_id=failed.id, lease_seconds=60)
                assert claim is not None
                if complete:
                    assert await finalize_ingestion_ready(
                        worker, job_id=claim.id, lease_token=claim.lease_token
                    )
                # Pin the committed boundary for observation. The old flush waits on
                # a revision/job, a locking retry on the document. Confirm the wait
                # on the other backend before releasing all three rows unchanged.
                await worker.execute(
                    select(Document.id)
                    .join(DocumentRevision, DocumentRevision.document_id == Document.id)
                    .join(IngestionJob, IngestionJob.document_revision_id == DocumentRevision.id)
                    .where(IngestionJob.id == claim.id)
                    .with_for_update()
                )
                resume.set()
                while not await worker.scalar(_BLOCKED, {"waiter": waiter}):
                    await asyncio.sleep(0.01)
                await worker.rollback()
        conflict = loser.result()

    async with db_factory() as session:
        job = await session.get(IngestionJob, failed.id)
        revision = await session.get(DocumentRevision, failed.document_revision_id)
        assert job.status == (
            IngestionJobStatus.SUCCEEDED if complete else IngestionJobStatus.PROCESSING
        )
        assert job.attempt_count == 1
        assert job.lease_token == (None if complete else claim.lease_token)
        assert (job.lease_expires_at is None) == complete
        assert revision.ingestion_status == (
            RevisionIngestionStatus.READY if complete else RevisionIngestionStatus.PROCESSING
        )
        await _assert_latest(session, bundle, revision.id if complete else bundle.revision_id)
    assert queue.job_ids == [failed.id]
    assert conflict is not None and conflict.status_code == 409
    assert conflict.code == "KNOWLEDGE_INGESTION_NOT_FAILED"


async def test_overlapping_index_completions_publish_newest_without_retry(db_factory):
    bundle = await _seed_bundle(db_factory)
    older = await _claim_revision(db_factory, bundle, 2)
    newer = await _claim_revision(db_factory, bundle, 3)
    locked = asyncio.Event()

    async def finish(session, claim):
        assert await finalize_ingestion_ready(
            session, job_id=claim.id, lease_token=claim.lease_token
        )

    # Pin two different backends across the transactions owned by finalize_ingestion_ready.
    engine = db_factory.kw["bind"]
    async with asyncio.timeout(10), engine.connect() as first, engine.connect() as second:
        waiter = await second.scalar(text("SELECT pg_backend_pid()"))
        await second.commit()

        def after_lock(conn, cursor, statement, parameters, execution_context, executemany):
            sql = statement.lower()
            if locked.is_set() or " for " not in sql:
                return
            if "from documents" not in sql and "from document_revisions" not in sql:
                return
            # Previously worker 3 held only revision 3. Worker 2 locked revision 2
            # and then waited for 3, so resuming 3 closed the deadlock cycle.
            # With a shared first lock worker 2 waits before taking revision 2.
            locked.set()
            while not conn.scalar(_BLOCKED, {"waiter": waiter}):
                await_only(asyncio.sleep(0.01))

        event.listen(first.sync_connection, "after_cursor_execute", after_lock)
        async with db_factory(bind=first) as a, db_factory(bind=second) as b:
            async with asyncio.TaskGroup() as group:
                group.create_task(finish(a, newer))
                await locked.wait()
                group.create_task(finish(b, older))

    async with db_factory() as session:
        for claim in (older, newer):
            job = await session.get(IngestionJob, claim.id)
            assert job.status == IngestionJobStatus.SUCCEEDED
            assert job.attempt_count == 1
            assert job.lease_token is None and job.lease_expires_at is None
        revisions = await session.scalars(
            select(DocumentRevision)
            .where(DocumentRevision.document_id == bundle.document_id)
            .order_by(DocumentRevision.revision_number)
        )
        rows = revisions.all()
        assert [row.ingestion_status for row in rows] == [RevisionIngestionStatus.READY] * 3
        assert [row.lifecycle_status for row in rows] == [
            RevisionLifecycleStatus.RETIRED,
            RevisionLifecycleStatus.RETIRED,
            RevisionLifecycleStatus.ACTIVE,
        ]
        await _assert_latest(session, bundle, newer.document_revision_id)
