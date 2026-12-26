"""Only synthetic rows in an in-memory session. No worker, broker or index."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from packages.knowledge import ingestion as ing
from packages.knowledge.chunking import chunk_candidate
from packages.knowledge.chunking_policy import ChunkingPolicy, ChunkingStrategy
from packages.knowledge.models import DocumentChunk, DocumentRevision, IngestionJob

pytestmark = pytest.mark.asyncio


@pytest.fixture
def world(monkeypatch):
    engine = create_engine("sqlite://")
    # SQLite returns naive UTC. Keep the synthetic clock in that same representation.
    clock = NS(now=datetime(2026, 1, 1))
    monkeypatch.setattr(ing, "_now", lambda: clock.now)
    with Session(engine, expire_on_commit=False) as db:
        integers = {"attempt_count", "ordinal", "chunk_size_chars", "chunk_overlap_chars"}
        for model in (IngestionJob, DocumentRevision, DocumentChunk):
            columns = ", ".join(
                f"{column.name} {'INTEGER' if column.name in integers else 'TEXT'}"
                for column in model.__table__.columns
            )
            db.connection().exec_driver_sql(f"CREATE TABLE {model.__tablename__} ({columns})")
        claim = ing.ClaimedIngestionJob(
            uuid4(),
            uuid4(),
            uuid4(),
            uuid4(),
            "title",
            "blob",
            "text/plain",
            "owner",
            "PARSING",
            1,
            ChunkingPolicy(ChunkingStrategy.FIXED, 80, 0),
        )
        scope = dict(workspace_id=claim.workspace_id, knowledge_base_id=claim.knowledge_base_id)
        job = IngestionJob(
            **scope,
            id=claim.id,
            document_revision_id=claim.document_revision_id,
            status="PROCESSING",
            stage="CHUNKING",
            lease_token="owner",
            attempt_count=1,
            lease_expires_at=clock.now + timedelta(seconds=10),
            created_at=clock.now - timedelta(minutes=4),
            updated_at=clock.now - timedelta(minutes=3),
        )
        rev = DocumentRevision(
            **scope,
            id=claim.document_revision_id,
            document_id=uuid4(),
            revision_number=1,
            ingestion_status="PROCESSING",
            blob_key="blob",
            media_type="text/plain",
            chunking_strategy="fixed_v1",
            chunk_size_chars=80,
            chunk_overlap_chars=0,
            lifecycle_status="ACTIVE",
            created_at=clock.now,
        )
        raw = db.connection().exec_driver_sql
        raw(
            "CREATE TABLE documents (id TEXT, name TEXT, workspace_id TEXT, knowledge_base_id TEXT)"
        )
        raw(
            "INSERT INTO documents VALUES (?,?,?,?)",
            (rev.document_id.hex, "title", rev.workspace_id.hex, rev.knowledge_base_id.hex),
        )
        db.add_all([job, rev])
        db.commit()

        @asynccontextmanager
        async def begin():
            with db.begin():
                yield

        session = NS(
            begin=begin,
            **{
                name: AsyncMock(side_effect=getattr(db, name))
                for name in ("scalar", "scalars", "execute", "commit", "rollback")
            },
        )
        chunk = chunk_candidate(rev.id, 0, "alpha", {"type": "text_range"})
        yield NS(db=db, session=session, claim=claim, job=job, clock=clock, chunk=chunk)
    engine.dispose()


async def persist(w, *chunks, **changes):
    return await ing.persist_chunks_and_advance(
        w.session, claim=replace(w.claim, **changes), chunks=chunks
    )


async def test_scoped_frozen_chunk_set_and_replay(world):
    w = world
    c = w.chunk
    for changes in (
        {"workspace_id": uuid4()},
        {"knowledge_base_id": uuid4()},
        {"document_revision_id": uuid4()},
        {"attempt_count": 2},
        {"blob_key": "other"},
        {"chunking_policy": replace(w.claim.chunking_policy, size_chars=81)},
    ):
        assert not await persist(w, c, **changes)
    assert not await persist(w)
    assert not await persist(w, c, c)
    assert not await persist(w, replace(c, text="changed"))
    assert not await persist(w, chunk_candidate(uuid4(), 0, c.text, c.locator))
    w.session.execute.assert_not_awaited()
    assert await persist(w, c)
    assert w.job.stage == "EMBEDDING"
    w.job.stage = "CHUNKING"
    w.db.commit()
    assert not await persist(w, replace(c, locator={"type": "wrong"}))
    assert not await persist(w, chunk_candidate(w.claim.document_revision_id, 0, "next", {}))
    assert await persist(w, c)
    assert w.session.execute.await_count == 1
    assert w.db.scalars(select(DocumentChunk.text)).all() == ["alpha"]


async def test_expiry_during_chunk_write_rolls_back_all_rows(world):
    w = world

    def delayed_write(*args):
        w.db.execute(*args)
        w.clock.now += timedelta(seconds=11)

    w.session.execute.side_effect = delayed_write
    assert not await persist(w, w.chunk)
    assert not w.db.scalars(select(DocumentChunk)).all()
    assert w.job.stage == "CHUNKING"


async def test_late_failure_and_out_of_order_transition_do_not_change_current_attempt(world):
    w = world
    bad = replace(w.claim, document_revision_id=uuid4())
    error = dict(claim=bad, error_code="OLD", safe_message="stale")
    assert not await ing.fail_ingestion_job(w.session, **error)
    assert not await ing.release_ingestion_for_retry(w.session, **error, retry_base_seconds=1)
    assert not await ing.advance_ingestion_stage(
        w.session,
        job_id=w.claim.id,
        lease_token="owner",
        expected_stage="CHUNKING",
        next_stage="INDEXING",
    )
    assert w.job.status == "PROCESSING" and w.job.stage == "CHUNKING"


async def test_lost_enqueue_does_not_starve_the_next_job_or_spin(world):
    w = world
    w.job.lease_expires_at = None
    w.job.updated_at = w.clock.now - timedelta(seconds=170)
    later = IngestionJob(
        id=uuid4(),
        status="PENDING",
        stage="PARSING",
        attempt_count=0,
        created_at=w.clock.now - timedelta(minutes=2),
        updated_at=w.clock.now - timedelta(minutes=2),
    )
    w.db.add(later)
    w.db.commit()
    settings = NS(
        knowledge_ingestion_enqueue_grace_seconds=30,
        knowledge_reconciliation_batch_size=1,
        knowledge_ingestion_max_attempts=3,
    )
    queue = NS(enqueue=AsyncMock(side_effect=[RuntimeError("lost"), None, None]))

    async def scan():
        return await ing.reconcile_ingestion_jobs(w.session, queue=queue, settings=settings)

    assert (await scan()).enqueue_failures == (w.claim.id,)
    assert w.job.lease_token is None and w.job.next_attempt_at is None
    w.clock.now += timedelta(seconds=1)
    assert (await scan()).requeued_job_ids == (later.id,)
    assert not (await scan()).requeued_job_ids
    w.clock.now += timedelta(seconds=29)
    assert (await scan()).requeued_job_ids == (w.claim.id,)


async def test_late_completion_cannot_replace_a_newer_ready_revision(world):
    w = world
    old = w.db.get(DocumentRevision, w.claim.document_revision_id)
    new = DocumentRevision(
        id=uuid4(),
        workspace_id=old.workspace_id,
        knowledge_base_id=old.knowledge_base_id,
        document_id=old.document_id,
        revision_number=2,
        ingestion_status="READY",
        lifecycle_status="ACTIVE",
        created_at=w.clock.now,
    )
    w.db.add(new)
    w.job.stage = "INDEXING"
    w.db.commit()
    assert await ing.finalize_ingestion_ready(w.session, job_id=w.claim.id, lease_token="owner")
    assert old.ingestion_status == "READY" and old.lifecycle_status == "RETIRED"
    assert new.ingestion_status == "READY" and new.lifecycle_status == "ACTIVE"


async def test_stale_job_cannot_fail_a_ready_revision(world):
    w = world
    rev = w.db.get(DocumentRevision, w.claim.document_revision_id)
    rev.ingestion_status = "READY"
    w.db.commit()
    assert not await ing.fail_ingestion_job(
        w.session, claim=w.claim, error_code="OLD", safe_message="late failure"
    )
    assert rev.ingestion_status == "READY"
