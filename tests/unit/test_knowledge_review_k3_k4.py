"""Exercise stale ORM state locally and inspect PostgreSQL lock targets."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from packages.core.errors.exceptions import AgentHubError
from packages.knowledge import ingestion
from packages.knowledge.models import Document, DocumentRevision, IngestionJob
from packages.knowledge.services import KnowledgeService

pytestmark = pytest.mark.asyncio


def _sql(statement):
    return str(statement.compile(dialect=postgresql.dialect()))


@pytest.mark.parametrize(
    ("status", "revision_status"),
    [("PENDING", "PENDING"), ("PROCESSING", "PROCESSING"), ("SUCCEEDED", "READY")],
)
async def test_late_retry_cannot_reset_a_claim_or_completion(status, revision_status):
    engine = create_engine("sqlite://")
    for model in (Document, DocumentRevision, IngestionJob):
        model.__table__.create(engine)
    scope = dict(workspace_id=uuid4(), knowledge_base_id=uuid4())
    document = Document(**scope, id=uuid4(), name="test")

    def failed_revision(number):
        return DocumentRevision(
            **scope,
            id=uuid4(),
            document_id=document.id,
            revision_number=number,
            original_filename="test.txt",
            blob_key=f"test-{number}",
            media_type="text/plain",
            file_size=1,
            ingestion_status="FAILED",
        )

    older, revision = failed_revision(1), failed_revision(2)
    old_job = IngestionJob(**scope, document_revision_id=older.id, status="FAILED")
    job = IngestionJob(**scope, document_revision_id=revision.id, status="FAILED", attempt_count=5)
    queue = AsyncMock()
    request = dict(
        context=SimpleNamespace(
            workspace_id=str(document.workspace_id), permissions={"knowledge_edit"}
        ),
        knowledge_base_id=document.knowledge_base_id,
        document_id=document.id,
        queue=queue,
    )
    retry = KnowledgeService().retry_document_ingestion
    with Session(engine, expire_on_commit=False) as late:
        late.add_all([document, older, old_job, revision, job])
        late.commit()
        with Session(engine, expire_on_commit=False) as winner:
            session = SimpleNamespace(
                scalar=AsyncMock(wraps=winner.scalar), commit=AsyncMock(wraps=winner.commit)
            )
            _, current, owned = await retry(session, **request)
            assert current.id == revision.id and owned.id == job.id
            parent, latest, failed = [_sql(c.args[0]) for c in session.scalar.await_args_list]
            assert "FOR NO KEY UPDATE" in parent
            assert "revision_number DESC" in latest and "FOR UPDATE" not in latest
            assert "ingestion_jobs.status =" in failed and "FOR UPDATE" in failed
            owned.status = status
            owned.attempt_count = 1
            current.ingestion_status = revision_status
            winner.commit()

        assert job.status == revision.ingestion_status == "FAILED"
        session = SimpleNamespace(
            scalar=AsyncMock(wraps=late.scalar), commit=AsyncMock(wraps=late.commit)
        )
        with pytest.raises(AgentHubError) as conflict:
            await retry(session, **request)
        assert conflict.value.status_code == 409
        session.commit.assert_not_awaited()
        queue.enqueue.assert_awaited_once_with(job.id)
        late.expire_all()
        assert older.ingestion_status == old_job.status == "FAILED"
        assert (job.status, job.attempt_count, revision.ingestion_status) == (
            status,
            1,
            revision_status,
        )
    engine.dispose()


@pytest.mark.parametrize("expires_while_waiting", [False, True])
async def test_finalize_locks_parent_before_job_and_ordered_revisions(
    monkeypatch, expires_while_waiting
):
    now = datetime.now(UTC)
    older = DocumentRevision(id=uuid4(), ingestion_status="PROCESSING", lifecycle_status="ACTIVE")
    newer = DocumentRevision(id=uuid4(), ingestion_status="READY", lifecycle_status="ACTIVE")
    job = IngestionJob(
        id=uuid4(),
        document_revision_id=older.id,
        status="PROCESSING",
        stage="INDEXING",
        lease_token="owner",
        lease_expires_at=now + timedelta(seconds=1),
    )
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[uuid4(), job])
    statements = []

    async def lock_revisions(statement):
        statements.extend(_sql(c.args[0]) for c in session.scalar.await_args_list)
        statements.append(_sql(statement))
        if expires_while_waiting:
            monkeypatch.setattr(ingestion, "_now", lambda: now + timedelta(seconds=2))
        return SimpleNamespace(all=lambda: [newer, older])

    monkeypatch.setattr(ingestion, "_now", lambda: now)
    session.scalars = lock_revisions
    completed = await ingestion.finalize_ingestion_ready(
        session, job_id=job.id, lease_token="owner"
    )
    parent, owner, revisions = statements
    assert parent.endswith("FOR NO KEY UPDATE OF documents")
    assert "FROM ingestion_jobs" in owner and owner.endswith("FOR UPDATE")
    assert "ORDER BY document_revisions.revision_number DESC FOR UPDATE" in revisions
    assert completed is not expires_while_waiting
    assert newer.lifecycle_status == "ACTIVE"
    if expires_while_waiting:
        assert job.status == older.ingestion_status == "PROCESSING"
    else:
        assert job.status == "SUCCEEDED"
        assert older.ingestion_status == "READY" and older.lifecycle_status == "RETIRED"
