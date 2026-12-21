"""A lock-only blocker must not let a timed-out worker extend its lease."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from packages.knowledge import ingestion
from packages.knowledge.models import IngestionJob
from tests.integration.test_m3f_snapshot import TEST_DATABASE_URL, _seed_bundle
from tests.integration.test_m3f_snapshot import db_factory as db_factory
from tests.integration.test_m3f_snapshot import migrated_database as migrated_database
from tests.integration.test_review_knowledge_concurrency import _BLOCKED, _claim_revision

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Requires disposable PostgreSQL"),
]


async def test_renewal_waits_past_expiry_without_takeover(db_factory, monkeypatch):
    bundle = await _seed_bundle(db_factory)
    claim = await _claim_revision(db_factory, bundle, 2)
    async with asyncio.timeout(10), db_factory() as holder, db_factory() as worker:
        job = await holder.scalar(
            select(IngestionJob).where(IngestionJob.id == claim.id).with_for_update()
        )
        expiry = job.lease_expires_at
        now = expiry - timedelta(seconds=1)
        monkeypatch.setattr(ingestion, "_now", lambda: now)
        pid = await worker.scalar(text("SELECT pg_backend_pid()"))
        async with asyncio.TaskGroup() as group:
            renewal = group.create_task(
                ingestion.renew_ingestion_lease(
                    worker, job_id=claim.id, lease_token=claim.lease_token, lease_seconds=60
                )
            )
            while not await holder.scalar(_BLOCKED, {"waiter": pid}):
                await asyncio.sleep(0.01)
            now = expiry
            await holder.rollback()
        assert not renewal.result()
        await holder.refresh(job)
        assert job.lease_expires_at == expiry and job.lease_token == claim.lease_token
    async with db_factory() as replacement:
        takeover = await ingestion.claim_ingestion_job(
            replacement, job_id=claim.id, lease_seconds=60
        )
        assert takeover is not None and takeover.lease_token != claim.lease_token
