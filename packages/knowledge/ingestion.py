"""Reliable ingestion state transitions and reconciliation."""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.config.settings import Settings, get_settings
from packages.knowledge.chunking import ChunkCandidate, chunk_candidate
from packages.knowledge.chunking_policy import ChunkingPolicy, ChunkingStrategy
from packages.knowledge.models import (
    Document,
    DocumentChunk,
    DocumentRevision,
    IngestionJob,
    IngestionJobStatus,
    IngestionStage,
    RevisionIngestionStatus,
    RevisionLifecycleStatus,
)
from packages.knowledge.queue import IngestionQueue

logger = logging.getLogger(__name__)

# Keep the write buffers bounded even when a revision has thousands of chunks.
_CHUNK_WRITE_BATCH_SIZE = 1_000


@dataclass(frozen=True)
class ClaimedIngestionJob:
    id: UUID
    workspace_id: UUID
    knowledge_base_id: UUID
    document_revision_id: UUID
    document_title: str
    blob_key: str
    media_type: str
    lease_token: str
    stage: str
    attempt_count: int
    chunking_policy: ChunkingPolicy | None


@dataclass(frozen=True)
class ReconciliationResult:
    requeued_job_ids: tuple[UUID, ...]
    failed_job_ids: tuple[UUID, ...]
    enqueue_failures: tuple[UUID, ...]


def _now() -> datetime:
    return datetime.now(UTC)


def _lease_is_valid(job: IngestionJob, lease_token: str, now: datetime) -> bool:
    return (
        job.status == IngestionJobStatus.PROCESSING
        and bool(lease_token)
        and job.lease_token == lease_token
        and job.lease_expires_at is not None
        and job.lease_expires_at > now
    )


def _matches_claim(job: IngestionJob, claim: ClaimedIngestionJob) -> bool:
    # A worker may have advanced the stage since claiming this attempt.
    return (
        job.id == claim.id
        and job.workspace_id == claim.workspace_id
        and job.knowledge_base_id == claim.knowledge_base_id
        and job.document_revision_id == claim.document_revision_id
        and job.attempt_count == claim.attempt_count
    )


async def claim_ingestion_job(
    session: AsyncSession,
    *,
    job_id: UUID,
    lease_seconds: int,
    settings: Settings | None = None,
) -> ClaimedIngestionJob | None:
    now = _now()
    settings = settings or get_settings()
    lease_token = secrets.token_urlsafe(32)[:64]
    lease_expires_at = now + timedelta(seconds=lease_seconds)
    due = or_(IngestionJob.next_attempt_at.is_(None), IngestionJob.next_attempt_at <= now)
    claimable = or_(
        and_(
            IngestionJob.status == IngestionJobStatus.PENDING,
            IngestionJob.stage.in_(tuple(IngestionStage)),
            due,
        ),
        and_(
            IngestionJob.status == IngestionJobStatus.PROCESSING,
            IngestionJob.stage.in_(tuple(IngestionStage)),
            or_(IngestionJob.lease_expires_at.is_(None), IngestionJob.lease_expires_at <= now),
        ),
    )
    result = await session.execute(
        update(IngestionJob)
        .where(
            IngestionJob.id == job_id,
            claimable,
            IngestionJob.attempt_count < settings.knowledge_ingestion_max_attempts,
        )
        .values(
            status=IngestionJobStatus.PROCESSING,
            lease_token=lease_token,
            lease_expires_at=lease_expires_at,
            attempt_count=IngestionJob.attempt_count + 1,
            next_attempt_at=None,
            updated_at=now,
        )
        .returning(IngestionJob)
        .execution_options(populate_existing=True)
    )
    job = result.scalar_one_or_none()
    if job is None:
        # Active owners (including the final legal attempt) remain undisturbed.
        exhausted = await session.scalar(
            select(IngestionJob)
            .where(
                IngestionJob.id == job_id,
                claimable,
                IngestionJob.attempt_count >= settings.knowledge_ingestion_max_attempts,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if exhausted is not None:
            await _exhaust_attempts(session, exhausted, now)
            await session.commit()
        else:
            await session.rollback()
        return None

    result = await session.execute(
        select(DocumentRevision, Document.name)
        .join(Document, Document.id == DocumentRevision.document_id)
        .where(
            DocumentRevision.id == job.document_revision_id,
            DocumentRevision.workspace_id == job.workspace_id,
            DocumentRevision.knowledge_base_id == job.knowledge_base_id,
            DocumentRevision.ingestion_status.in_(
                (RevisionIngestionStatus.PENDING, RevisionIngestionStatus.PROCESSING)
            ),
            Document.workspace_id == job.workspace_id,
            Document.knowledge_base_id == job.knowledge_base_id,
        )
        .with_for_update(of=DocumentRevision)
        .execution_options(populate_existing=True)
    )
    row = result.one_or_none()
    if row is None or not _lease_is_valid(job, lease_token, _now()):
        await session.rollback()
        return None
    revision, document_title = row
    revision.ingestion_status = RevisionIngestionStatus.PROCESSING
    if revision.chunking_strategy is None and job.stage in (
        IngestionStage.PARSING,
        IngestionStage.CHUNKING,
    ):
        # An upload queued before the migration used the worker's fixed window.
        # Freeze it on the first claim, before parsing can be retried. Never
        # infer parameters for historical chunks already being embedded/indexed.
        legacy = ChunkingPolicy.resolve(ChunkingStrategy.FIXED, revision.media_type, settings)
        revision.chunking_strategy = legacy.strategy
        revision.chunk_size_chars = legacy.size_chars
        revision.chunk_overlap_chars = legacy.overlap_chars
    policy = None
    if revision.chunking_strategy is not None:
        assert revision.chunk_size_chars is not None and revision.chunk_overlap_chars is not None
        policy = ChunkingPolicy(
            ChunkingStrategy(revision.chunking_strategy),
            revision.chunk_size_chars,
            revision.chunk_overlap_chars,
        )
    claimed = ClaimedIngestionJob(
        id=job.id,
        workspace_id=job.workspace_id,
        knowledge_base_id=job.knowledge_base_id,
        document_revision_id=job.document_revision_id,
        document_title=document_title,
        blob_key=revision.blob_key,
        media_type=revision.media_type,
        lease_token=lease_token,
        stage=job.stage,
        attempt_count=job.attempt_count,
        chunking_policy=policy,
    )
    await session.commit()
    return claimed


async def _lock_owned_job(
    session: AsyncSession, job_id: UUID, lease_token: str
) -> IngestionJob | None:
    # A conditional UPDATE can wait behind a row lock with its pre-wait
    # timestamp. Check expiry after acquiring the lock, even if no row changed.
    job = await session.scalar(
        select(IngestionJob)
        .where(
            IngestionJob.id == job_id,
            IngestionJob.status == IngestionJobStatus.PROCESSING,
            IngestionJob.lease_token == lease_token,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None or not _lease_is_valid(job, lease_token, _now()):
        await session.rollback()
        return None
    return job


async def renew_ingestion_lease(
    session: AsyncSession,
    *,
    job_id: UUID,
    lease_token: str,
    lease_seconds: int,
) -> bool:
    job = await _lock_owned_job(session, job_id, lease_token)
    if job is None:
        return False
    now = _now()
    if not _lease_is_valid(job, lease_token, now):
        await session.rollback()
        return False
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)
    job.updated_at = now
    await session.commit()
    return True


async def advance_ingestion_stage(
    session: AsyncSession,
    *,
    job_id: UUID,
    lease_token: str,
    expected_stage: str,
    next_stage: str,
) -> bool:
    job = await _lock_owned_job(session, job_id, lease_token)
    if job is None:
        return False
    if job.stage != expected_stage or (expected_stage, next_stage) not in (
        (IngestionStage.PARSING, IngestionStage.CHUNKING),
        (IngestionStage.EMBEDDING, IngestionStage.INDEXING),
    ):
        await session.rollback()
        return False
    job.stage = next_stage
    job.updated_at = _now()
    await session.commit()
    return True


async def persist_chunks_and_advance(
    session: AsyncSession,
    *,
    claim: ClaimedIngestionJob,
    chunks: tuple[ChunkCandidate, ...],
) -> bool:
    async with session.begin():
        job = await session.scalar(
            select(IngestionJob)
            .where(IngestionJob.id == claim.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        now = _now()
        if job is None or not _lease_is_valid(job, claim.lease_token, now):
            return False
        if job.stage != IngestionStage.CHUNKING or not _matches_claim(job, claim):
            return False
        policy = claim.chunking_policy
        if (
            not chunks
            or policy is None
            or claim.stage not in (IngestionStage.PARSING, IngestionStage.CHUNKING)
        ):
            return False
        for ordinal, chunk in enumerate(chunks):
            if (
                type(chunk.ordinal) is not int
                or not chunk.text.strip()
                or len(chunk.text) > policy.size_chars
                or chunk
                != chunk_candidate(job.document_revision_id, ordinal, chunk.text, chunk.locator)
            ):
                return False
        document_id = await session.scalar(
            select(DocumentRevision.document_id).where(
                DocumentRevision.id == job.document_revision_id,
                DocumentRevision.workspace_id == job.workspace_id,
                DocumentRevision.knowledge_base_id == job.knowledge_base_id,
                DocumentRevision.ingestion_status == RevisionIngestionStatus.PROCESSING,
                DocumentRevision.blob_key == claim.blob_key,
                DocumentRevision.media_type == claim.media_type,
                DocumentRevision.chunking_strategy == policy.strategy,
                DocumentRevision.chunk_size_chars == policy.size_chars,
                DocumentRevision.chunk_overlap_chars == policy.overlap_chars,
            )
        )
        if document_id is None:
            return False
        # The job lock serializes the entire set. A replay may reuse an identical
        # set but cannot move a global chunk ID or mix two splits of a revision.
        existing = (
            await session.scalars(
                select(DocumentChunk)
                .where(
                    DocumentChunk.workspace_id == job.workspace_id,
                    DocumentChunk.knowledge_base_id == job.knowledge_base_id,
                    DocumentChunk.document_revision_id == job.document_revision_id,
                )
                .order_by(DocumentChunk.ordinal)
                .execution_options(populate_existing=True)
            )
        ).all()
        if existing and (
            len(existing) != len(chunks)
            or any(
                ChunkCandidate(
                    row.chunk_id, row.ordinal, row.normalized_content_hash, row.text, row.locator
                )
                != chunk
                for row, chunk in zip(existing, chunks, strict=True)
            )
        ):
            return False
        chunk_insert = insert(DocumentChunk.__table__)
        # Bind rows separately: a single multi-VALUES statement exceeds
        # asyncpg's 32,767-argument limit at 3,277 chunks. All batches and
        # the stage transition still commit together under the job lock.
        for batch in batched(() if existing else chunks, _CHUNK_WRITE_BATCH_SIZE):
            await session.execute(
                chunk_insert,
                [
                    {
                        "id": uuid4(),
                        "chunk_id": chunk.chunk_id,
                        "workspace_id": claim.workspace_id,
                        "knowledge_base_id": claim.knowledge_base_id,
                        "document_id": document_id,
                        "document_revision_id": claim.document_revision_id,
                        "ordinal": chunk.ordinal,
                        "normalized_content_hash": chunk.normalized_content_hash,
                        "text": chunk.text,
                        "locator": chunk.locator,
                    }
                    for chunk in batch
                ],
            )
        now = _now()
        if not _lease_is_valid(job, claim.lease_token, now):
            await session.rollback()
            return False
        job.stage = IngestionStage.EMBEDDING
        job.updated_at = now
    return True


async def finalize_ingestion_ready(
    session: AsyncSession,
    *,
    job_id: UUID,
    lease_token: str,
) -> bool:
    """Finalize only after the external index has acknowledged the upsert."""

    async with session.begin():
        # Share the upload/retry lock order: document, job, then revisions.
        # Lock only the parent here, never each worker's own revision first.
        document_id = await session.scalar(
            select(Document.id)
            .join(DocumentRevision, DocumentRevision.document_id == Document.id)
            .join(IngestionJob, IngestionJob.document_revision_id == DocumentRevision.id)
            .where(IngestionJob.id == job_id)
            .with_for_update(of=Document, key_share=True)
        )
        if document_id is None:
            return False
        job = await session.scalar(
            select(IngestionJob)
            .where(
                IngestionJob.id == job_id,
                IngestionJob.status == IngestionJobStatus.PROCESSING,
                IngestionJob.stage == IngestionStage.INDEXING,
                IngestionJob.lease_token == lease_token,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None or not _lease_is_valid(job, lease_token, _now()):
            return False

        revisions = (
            await session.scalars(
                select(DocumentRevision)
                .where(DocumentRevision.document_id == document_id)
                .order_by(DocumentRevision.revision_number.desc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        revision = next((item for item in revisions if item.id == job.document_revision_id), None)
        now = _now()
        if (
            revision is None
            or revision.ingestion_status != RevisionIngestionStatus.PROCESSING
            or not _lease_is_valid(job, lease_token, now)
        ):
            return False
        revision.ingestion_status = RevisionIngestionStatus.READY
        # Completion changes ingestion state, never restores a deleted or
        # retired revision. Only the newest active READY revision stays active.
        active_ready = [
            item
            for item in revisions
            if item.ingestion_status == RevisionIngestionStatus.READY
            and item.lifecycle_status == RevisionLifecycleStatus.ACTIVE
        ]
        for item in active_ready[1:]:
            item.lifecycle_status = RevisionLifecycleStatus.RETIRED

        job.status = IngestionJobStatus.SUCCEEDED
        job.lease_token = None
        job.lease_expires_at = None
        job.next_attempt_at = None
        job.last_error_code = None
        job.safe_error_message = None
        job.updated_at = now
    return True


async def release_ingestion_for_retry(
    session: AsyncSession,
    *,
    claim: ClaimedIngestionJob,
    error_code: str,
    safe_message: str,
    retry_base_seconds: int,
) -> bool:
    job = await _lock_owned_job(session, claim.id, claim.lease_token)
    if job is None:
        return False
    if not _matches_claim(job, claim):
        await session.rollback()
        return False
    now = _now()
    delay_seconds = retry_base_seconds * (2 ** max(claim.attempt_count - 1, 0))
    job.status = IngestionJobStatus.PENDING
    job.lease_token = None
    job.lease_expires_at = None
    job.next_attempt_at = now + timedelta(seconds=delay_seconds)
    job.last_error_code = error_code
    job.safe_error_message = safe_message
    job.updated_at = now
    await session.commit()
    return True


async def fail_ingestion_job(
    session: AsyncSession,
    *,
    claim: ClaimedIngestionJob,
    error_code: str,
    safe_message: str,
) -> bool:
    job = await _lock_owned_job(session, claim.id, claim.lease_token)
    if job is None:
        return False
    if not _matches_claim(job, claim):
        await session.rollback()
        return False
    result = await session.execute(
        update(DocumentRevision)
        .where(
            DocumentRevision.id == job.document_revision_id,
            DocumentRevision.workspace_id == job.workspace_id,
            DocumentRevision.knowledge_base_id == job.knowledge_base_id,
            DocumentRevision.ingestion_status == RevisionIngestionStatus.PROCESSING,
        )
        .values(ingestion_status=RevisionIngestionStatus.FAILED)
    )
    now = _now()
    if result.rowcount == 0 or not _lease_is_valid(job, claim.lease_token, now):
        await session.rollback()
        return False
    job.status = IngestionJobStatus.FAILED
    job.lease_token = None
    job.lease_expires_at = None
    job.last_error_code = error_code
    job.safe_error_message = safe_message
    job.updated_at = now
    await session.commit()
    return True


async def _exhaust_attempts(session: AsyncSession, job: IngestionJob, now: datetime) -> None:
    """Finish a locked, claimable job without incrementing successful claims."""
    job.next_attempt_at = None
    job.status = IngestionJobStatus.FAILED
    job.lease_token = None
    job.lease_expires_at = None
    job.last_error_code = "MAX_ATTEMPTS_EXCEEDED"
    job.safe_error_message = "The ingestion job exceeded its retry limit."
    job.updated_at = now
    await session.execute(
        update(DocumentRevision)
        .where(
            DocumentRevision.id == job.document_revision_id,
            DocumentRevision.workspace_id == job.workspace_id,
            DocumentRevision.knowledge_base_id == job.knowledge_base_id,
            DocumentRevision.ingestion_status.in_(
                (RevisionIngestionStatus.PENDING, RevisionIngestionStatus.PROCESSING)
            ),
        )
        .values(ingestion_status=RevisionIngestionStatus.FAILED)
    )


async def reconcile_ingestion_jobs(
    session: AsyncSession,
    *,
    queue: IngestionQueue,
    settings: Settings,
) -> ReconciliationResult:
    now = _now()
    grace_cutoff = now - timedelta(seconds=settings.knowledge_ingestion_enqueue_grace_seconds)
    due_pending = and_(
        IngestionJob.status == IngestionJobStatus.PENDING,
        IngestionJob.stage.in_(tuple(IngestionStage)),
        IngestionJob.created_at <= grace_cutoff,
        or_(
            and_(IngestionJob.next_attempt_at.is_(None), IngestionJob.updated_at <= grace_cutoff),
            IngestionJob.next_attempt_at <= now,
        ),
    )
    stale_processing = and_(
        IngestionJob.status == IngestionJobStatus.PROCESSING,
        IngestionJob.stage.in_(tuple(IngestionStage)),
        or_(IngestionJob.lease_expires_at.is_(None), IngestionJob.lease_expires_at <= now),
    )
    result = await session.scalars(
        select(IngestionJob)
        .where(or_(due_pending, stale_processing))
        .order_by(IngestionJob.updated_at, IngestionJob.id)
        .limit(settings.knowledge_reconciliation_batch_size)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    jobs = list(result)
    requeued: list[UUID] = []
    failed: list[UUID] = []
    for job in jobs:
        if job.attempt_count >= settings.knowledge_ingestion_max_attempts:
            await _exhaust_attempts(session, job, now)
            failed.append(job.id)
            continue
        job.status = IngestionJobStatus.PENDING
        job.lease_token = None
        job.lease_expires_at = None
        # Consumers can claim immediately. Only a second reconciliation scan
        # should wait for the delivery grace period.
        job.next_attempt_at = None
        job.updated_at = now
        requeued.append(job.id)
    await session.commit()

    enqueue_failures: list[UUID] = []
    for job_id in requeued:
        try:
            await queue.enqueue(job_id)
        except Exception:
            enqueue_failures.append(job_id)
            logger.warning(
                "knowledge_ingestion_reconciliation_enqueue_failed",
                extra={"job_id": str(job_id)},
            )
    return ReconciliationResult(tuple(requeued), tuple(failed), tuple(enqueue_failures))


__all__ = [
    "ClaimedIngestionJob",
    "ReconciliationResult",
    "advance_ingestion_stage",
    "claim_ingestion_job",
    "fail_ingestion_job",
    "finalize_ingestion_ready",
    "persist_chunks_and_advance",
    "reconcile_ingestion_jobs",
    "release_ingestion_for_retry",
    "renew_ingestion_lease",
]
