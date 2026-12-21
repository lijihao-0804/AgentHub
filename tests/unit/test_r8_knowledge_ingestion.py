"""Completion and lease checks at the lock boundary."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.knowledge import ingestion
from packages.knowledge.models import DocumentRevision, IngestionJob

pytestmark = pytest.mark.asyncio


def _owner(now):
    return IngestionJob(
        id=uuid4(),
        document_revision_id=uuid4(),
        status="PROCESSING",
        stage="INDEXING",
        lease_token="owner",
        lease_expires_at=now + timedelta(seconds=30),
        attempt_count=1,
    )


@pytest.mark.parametrize("hidden", ["DELETED", "RETIRED"])
@pytest.mark.parametrize("finishing_hidden", [False, True])
async def test_completion_never_republishes_inactive_revision(hidden, finishing_hidden):
    job = _owner(datetime.now(UTC))
    newest = DocumentRevision(id=uuid4(), ingestion_status="READY", lifecycle_status=hidden)
    active = DocumentRevision(id=uuid4(), ingestion_status="READY", lifecycle_status="ACTIVE")
    finishing = newest if finishing_hidden else active
    finishing.id = job.document_revision_id
    finishing.ingestion_status = "PROCESSING"
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[uuid4(), job])
    session.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: [newest, active]))
    assert await ingestion.finalize_ingestion_ready(session, job_id=job.id, lease_token="owner")
    assert job.status == "SUCCEEDED" and finishing.ingestion_status == "READY"
    assert newest.lifecycle_status == hidden
    assert active.lifecycle_status == "ACTIVE"


@pytest.mark.parametrize("transition", ["renew", "advance", "retry", "fail"])
@pytest.mark.parametrize("expired", [False, True])
async def test_lease_after_job_lock_wait(monkeypatch, transition, expired):
    now = datetime.now(UTC)
    job = _owner(now)
    expiry = job.lease_expires_at
    monkeypatch.setattr(ingestion, "_now", lambda: now)

    async def lock(_statement):
        nonlocal now
        now = expiry if expired else expiry - timedelta(seconds=1)
        return job

    session = AsyncMock()
    session.scalar.side_effect = lock
    owner = dict(job_id=job.id, lease_token=job.lease_token)
    failure = dict(claim=job, error_code="INDEX_FAILED", safe_message="Index failed")
    if transition == "renew":
        changed = await ingestion.renew_ingestion_lease(session, **owner, lease_seconds=60)
    elif transition == "advance":
        job.stage = "EMBEDDING"
        changed = await ingestion.advance_ingestion_stage(
            session, **owner, expected_stage="EMBEDDING", next_stage="INDEXING"
        )
        assert job.stage == ("EMBEDDING" if expired else "INDEXING")
    elif transition == "retry":
        changed = await ingestion.release_ingestion_for_retry(
            session, **failure, retry_base_seconds=1
        )
    else:
        changed = await ingestion.fail_ingestion_job(session, **failure)
    assert changed is not expired
    if expired:
        assert job.status == "PROCESSING" and job.lease_token == "owner"
        assert job.lease_expires_at == expiry
        session.execute.assert_not_awaited()
        session.commit.assert_not_awaited()
        return
    session.commit.assert_awaited_once()
    if transition == "renew":
        assert job.lease_expires_at == now + timedelta(seconds=60)
    elif transition in {"retry", "fail"}:
        assert job.lease_token is job.lease_expires_at is None
        assert job.last_error_code == "INDEX_FAILED"
        if transition == "retry":
            assert job.status == "PENDING" and job.next_attempt_at == now + timedelta(seconds=1)
        else:
            assert job.status == "FAILED"
            session.execute.assert_awaited_once()
