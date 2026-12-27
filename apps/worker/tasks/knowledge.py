from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.knowledge.adapters.celery_queue import CeleryIngestionQueue
from packages.knowledge.blob_store import BlobStoreError, LocalBlobStore
from packages.knowledge.composition import (
    RetrievalComponents,
    RetrievalComponentsFactory,
    document_parser_from_settings,
    production_retrieval_components,
)
from packages.knowledge.contracts import (
    DenseEmbedder,
    KnowledgeProviderError,
    SparseEncoder,
    SparseEncoding,
    VectorIndex,
    VectorRecord,
    provider_error_is_retryable,
)
from packages.knowledge.ingestion import (
    ClaimedIngestionJob,
    advance_ingestion_stage,
    claim_ingestion_job,
    fail_ingestion_job,
    finalize_ingestion_ready,
    persist_chunks_and_advance,
    reconcile_ingestion_jobs,
    release_ingestion_for_retry,
    renew_ingestion_lease,
)
from packages.knowledge.ingestion_vectors import StagingUnavailable, encoded_batches
from packages.knowledge.models import (
    DocumentChunk,
    IngestionJob,
    IngestionJobStatus,
    IngestionStage,
)
from packages.knowledge.parser import DocumentParseError
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_cache import encoder_fingerprint, resolve_document_vectors
from packages.observability import NoopTraceSink, ProductionTraceSink
from packages.observability.contracts import TraceSink, TraceSpan

logger = logging.getLogger(__name__)

# Keep 1024-dimensional vectors and their serialized HTTP request bounded per write.
_INDEX_BATCH_SIZE = 64


IndexingComponents = RetrievalComponents
IndexingComponentsFactory = RetrievalComponentsFactory


@dataclass(frozen=True)
class _IndexingOutcome:
    terminal_error: tuple[str, str] | None
    retryable_error: tuple[str, str] | None
    stale: bool
    chunk_count: int
    point_count: int


async def _safe_trace_start(
    sink: TraceSink,
    name: str,
    attributes: Mapping[str, object],
) -> TraceSpan | None:
    try:
        return await sink.start_span(name, attributes)
    except Exception:
        logger.warning("knowledge_trace_start_failed", extra={"span": name})
        return None


async def _safe_trace_end(
    span: TraceSpan | None,
    *,
    attributes: Mapping[str, object],
    status: str,
    failure_code: str | None,
) -> None:
    if span is None:
        return
    try:
        await span.end(attributes=attributes, status=status, failure_code=failure_code)
    except Exception:
        logger.warning("knowledge_trace_end_failed")


class _LeaseLost(Exception):
    pass


class _ClaimGuard:
    def __init__(self, factory, claim: ClaimedIngestionJob, *, started: float | None = None):
        self.factory = factory
        self.claim = claim
        self.lost = asyncio.Event()
        self.last_attempt = time.monotonic() if started is None else started

    async def check(self) -> None:
        if not self.lost.is_set():
            async with self.factory() as session:
                owned = await session.scalar(
                    select(IngestionJob.id).where(
                        IngestionJob.id == self.claim.id,
                        IngestionJob.workspace_id == self.claim.workspace_id,
                        IngestionJob.knowledge_base_id == self.claim.knowledge_base_id,
                        IngestionJob.document_revision_id == self.claim.document_revision_id,
                        IngestionJob.attempt_count == self.claim.attempt_count,
                        IngestionJob.status == IngestionJobStatus.PROCESSING,
                        IngestionJob.lease_token == self.claim.lease_token,
                        IngestionJob.lease_expires_at > func.clock_timestamp(),
                    )
                )
            if owned is not None and not self.lost.is_set():
                return
            self.lost.set()
        raise _LeaseLost


async def _renew_with_retry(guard: _ClaimGuard, seconds: int) -> bool:
    # A response can be lost after COMMIT. Retry only this owner's conditional
    # renewal, never the external write. No retry beyond the last known lease.
    deadline = guard.last_attempt + seconds
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(0.1 * attempt)
        started = time.monotonic()
        if guard.lost.is_set() or started >= deadline:
            return False
        try:
            async with asyncio.timeout(deadline - started), guard.factory() as session:
                renewed = await renew_ingestion_lease(
                    session,
                    job_id=guard.claim.id,
                    lease_token=guard.claim.lease_token,
                    lease_seconds=seconds,
                )
        except (PoolTimeout, TimeoutError, ConnectionError):
            continue
        except DBAPIError as exc:
            if not exc.connection_invalidated and getattr(exc.orig, "sqlstate", None) not in {
                "40001",
                "40P01",
                "55P03",
            }:
                raise
            continue
        if renewed:
            guard.last_attempt = started
        return renewed
    return False


async def _renew_lease_loop(guard: _ClaimGuard, settings: Settings) -> None:
    try:
        while True:
            due = guard.last_attempt + settings.knowledge_ingestion_lease_renewal_seconds
            await asyncio.sleep(max(0, due - time.monotonic()))
            if not await _renew_with_retry(guard, settings.knowledge_ingestion_lease_seconds):
                break
    except SQLAlchemyError:
        logger.warning(
            "knowledge_ingestion_lease_unconfirmed", extra={"job_id": str(guard.claim.id)}
        )
    guard.lost.set()


async def _cancel_renewal(task: asyncio.Task[None]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _finalize_claim(
    factory,
    claim: ClaimedIngestionJob,
    *,
    terminal_error: tuple[str, str] | None = None,
    retryable_error: tuple[str, str] | None = None,
    settings: Settings,
) -> str:
    async with factory() as session:
        if terminal_error is not None:
            finalized = await fail_ingestion_job(
                session,
                claim=claim,
                error_code=terminal_error[0],
                safe_message=terminal_error[1],
            )
            return "failed" if finalized else "stale"
        elif retryable_error is not None:
            if claim.attempt_count >= settings.knowledge_ingestion_max_attempts:
                finalized = await fail_ingestion_job(
                    session,
                    claim=claim,
                    error_code="MAX_ATTEMPTS_EXCEEDED",
                    safe_message="The ingestion job exceeded its retry limit.",
                )
                return "failed" if finalized else "stale"
            else:
                released = await release_ingestion_for_retry(
                    session,
                    claim=claim,
                    error_code=retryable_error[0],
                    safe_message=retryable_error[1],
                    retry_base_seconds=settings.knowledge_ingestion_retry_base_seconds,
                )
                return "retrying" if released else "stale"
    return "succeeded"


def _production_indexing_components(settings: Settings) -> IndexingComponents:
    return production_retrieval_components(settings)


def _indexing_components(
    settings: Settings,
    *,
    factory: IndexingComponentsFactory | None = None,
) -> IndexingComponents:
    selected_factory = factory or _production_indexing_components
    return selected_factory(settings)


async def _load_chunks(factory, revision_id: UUID) -> list[DocumentChunk]:
    async with factory() as session:
        result = await session.scalars(
            select(DocumentChunk)
            .where(DocumentChunk.document_revision_id == revision_id)
            .order_by(DocumentChunk.ordinal, DocumentChunk.chunk_id)
        )
        return list(result)


def _vector_records(
    claim: ClaimedIngestionJob,
    chunks: Sequence[DocumentChunk],
    dense: DenseEmbedder,
    sparse: SparseEncoder,
) -> tuple[VectorRecord, ...]:
    texts = [chunk.text for chunk in chunks]
    dense_vectors = dense.embed_documents(texts)
    sparse_vectors = sparse.encode_documents(texts)
    return _assemble_records(claim, chunks, dense_vectors, sparse_vectors)


def _assemble_records(
    claim: ClaimedIngestionJob,
    chunks: Sequence[DocumentChunk],
    dense_vectors: Sequence[Sequence[float]],
    sparse_vectors: Sequence[SparseEncoding],
) -> tuple[VectorRecord, ...]:
    if len(dense_vectors) != len(chunks) or len(sparse_vectors) != len(chunks):
        raise KnowledgeProviderError(
            "INVALID_PROVIDER_RESULT",
            "The embedding provider returned an invalid result.",
        )
    # The standalone benchmark can supply a synthetic multi-document claim.
    title = getattr(claim, "document_title", None)
    return tuple(
        VectorRecord(
            point_id=deterministic_point_id(chunk.chunk_id),
            chunk_id=chunk.chunk_id,
            dense=tuple(dense_vectors[index]),
            sparse=sparse_vectors[index],
            payload={
                "workspace_id": str(claim.workspace_id),
                "knowledge_base_id": str(claim.knowledge_base_id),
                "document_id": str(chunk.document_id),
                **({"document_title": title} if title is not None else {}),
                "document_revision_id": str(chunk.document_revision_id),
                "chunk_id": chunk.chunk_id,
                "locator": chunk.locator,
            },
        )
        for index, chunk in enumerate(chunks)
    )


async def _index_claim(
    factory,
    claim: ClaimedIngestionJob,
    *,
    dense: DenseEmbedder,
    sparse: SparseEncoder,
    index: VectorIndex,
    guard: _ClaimGuard,
    cache_enabled: bool = True,
) -> _IndexingOutcome:
    await guard.check()
    chunks = await _load_chunks(factory, claim.document_revision_id)
    if not chunks:
        return _IndexingOutcome(
            ("EMPTY_CHUNKS", "The document contains no indexed chunks."),
            None,
            False,
            0,
            0,
        )

    point_count = 0
    try:
        await guard.check()
        dense_key = await asyncio.to_thread(encoder_fingerprint, dense) if cache_enabled else None
        await guard.check()
        sparse_key = await asyncio.to_thread(encoder_fingerprint, sparse) if cache_enabled else None

        async def encode(batch: tuple[DocumentChunk, ...]):
            texts = [chunk.text for chunk in batch]
            await guard.check()
            dense_vectors = await resolve_document_vectors(
                factory,
                claim.workspace_id,
                texts,
                dense.embed_documents,
                modality="dense",
                fingerprint=dense_key,
                dimension=dense.dimension,
                check_owner=guard.check,
            )
            await guard.check()
            sparse_vectors = await resolve_document_vectors(
                factory,
                claim.workspace_id,
                texts,
                sparse.encode_documents,
                modality="sparse",
                fingerprint=sparse_key,
                check_owner=guard.check,
            )
            return dense_vectors, sparse_vectors

        batches = encoded_batches(
            chunks,
            batch_size=_INDEX_BATCH_SIZE,
            dimension=dense.dimension,
            encode=encode,
            first_pass=claim.stage == IngestionStage.EMBEDDING,
        )
        async with aclosing(batches):
            async for batch, (dense_vectors, sparse_vectors) in batches:
                await guard.check()
                records = _assemble_records(claim, batch, dense_vectors, sparse_vectors)
                if point_count == 0:
                    if claim.stage == IngestionStage.EMBEDDING:
                        async with factory() as session:
                            transitioned = await advance_ingestion_stage(
                                session,
                                job_id=claim.id,
                                lease_token=claim.lease_token,
                                expected_stage=IngestionStage.EMBEDDING,
                                next_stage=IngestionStage.INDEXING,
                            )
                        if not transitioned:
                            return _IndexingOutcome(None, None, True, len(chunks), 0)
                    await guard.check()
                    await asyncio.to_thread(index.ensure_collection)
                # Once submitted, the external write may finish after takeover.
                # Replay uses the same immutable revision and deterministic point ids.
                await guard.check()
                await asyncio.to_thread(index.upsert, records)
                point_count += len(records)
        await guard.check()
    except _LeaseLost:
        return _IndexingOutcome(None, None, True, len(chunks), point_count)
    except StagingUnavailable:
        error = ("INDEX_STAGING_UNAVAILABLE", "Temporary vector storage is unavailable.")
        return _IndexingOutcome(None, error, False, len(chunks), point_count)
    except KnowledgeProviderError as exc:
        error = (exc.code, exc.message)
        if provider_error_is_retryable(exc.code):
            return _IndexingOutcome(None, error, False, len(chunks), point_count)
        return _IndexingOutcome(error, None, False, len(chunks), point_count)

    async with factory() as session:
        finalized = await finalize_ingestion_ready(
            session,
            job_id=claim.id,
            lease_token=claim.lease_token,
        )
    return _IndexingOutcome(None, None, not finalized, len(chunks), point_count)


async def _process_knowledge_ingestion(
    job_id: UUID,
    settings: Settings,
    *,
    indexing_factory: IndexingComponentsFactory | None = None,
    trace_sink: TraceSink | None = None,
    session_factory=None,
) -> None:
    engine = None
    if session_factory is None:
        engine, factory = create_database(settings.database_url)
    else:
        factory = session_factory
    try:
        claim_started = time.monotonic()
        async with factory() as session:
            claim = await claim_ingestion_job(
                session,
                job_id=job_id,
                lease_seconds=settings.knowledge_ingestion_lease_seconds,
                settings=settings,
            )
        if claim is None:
            return

        trace_span = await _safe_trace_start(
            trace_sink or NoopTraceSink(),
            "knowledge.ingest",
            {
                "workspace_id": str(claim.workspace_id),
                "knowledge_base_id": str(claim.knowledge_base_id),
                "document_revision_id": str(claim.document_revision_id),
                "job_id": str(claim.id),
                "stage": claim.stage,
                "attempt_count": claim.attempt_count,
            },
        )
        started = time.perf_counter()
        chunk_count = 0
        point_count = 0
        final_status = "succeeded"
        failure_code: str | None = None
        guard = _ClaimGuard(factory, claim, started=claim_started)
        renewal_task = asyncio.create_task(_renew_lease_loop(guard, settings))
        terminal_error: tuple[str, str] | None = None
        retryable_error: tuple[str, str] | None = None
        stale = False
        try:
            try:
                if claim.stage in (IngestionStage.PARSING, IngestionStage.CHUNKING):
                    await guard.check()
                    parsed = await document_parser_from_settings(settings).parse_blob(
                        LocalBlobStore(settings.blob_root),
                        claim.blob_key,
                        media_type=claim.media_type,
                    )
                    await guard.check()
                    if claim.stage == IngestionStage.PARSING:
                        async with factory() as session:
                            transitioned = await advance_ingestion_stage(
                                session,
                                job_id=claim.id,
                                lease_token=claim.lease_token,
                                expected_stage=IngestionStage.PARSING,
                                next_stage=IngestionStage.CHUNKING,
                            )
                        if not transitioned:
                            stale = True
                    if not stale:
                        await guard.check()
                        try:
                            assert claim.chunking_policy is not None
                            chunks = await asyncio.to_thread(
                                claim.chunking_policy.build,
                                claim.document_revision_id,
                                parsed,
                                media_type=claim.media_type,
                            )
                            if not chunks:
                                raise DocumentParseError(
                                    "PARSE_FAILED", "The document contains no usable text."
                                )
                        except DocumentParseError as exc:
                            terminal_error = (exc.code, exc.message)
                        except Exception:
                            terminal_error = (
                                "CHUNKING_FAILED",
                                "The document could not be chunked.",
                            )
                        else:
                            await guard.check()
                            async with factory() as session:
                                persisted = await persist_chunks_and_advance(
                                    session,
                                    claim=claim,
                                    chunks=chunks,
                                )
                            if not persisted:
                                stale = True
                            else:
                                chunk_count = len(chunks)
                                claim = replace(claim, stage=IngestionStage.EMBEDDING)

                if not stale and terminal_error is None:
                    await guard.check()
                    components = _indexing_components(settings, factory=indexing_factory)
                    outcome = await _index_claim(
                        factory,
                        claim,
                        dense=components.dense,
                        sparse=components.sparse,
                        index=components.index,
                        guard=guard,
                        cache_enabled=settings.knowledge_vector_cache_enabled,
                    )
                    terminal_error = outcome.terminal_error
                    retryable_error = outcome.retryable_error
                    stale = outcome.stale
                    chunk_count = max(chunk_count, outcome.chunk_count)
                    point_count = outcome.point_count
            except _LeaseLost:
                stale = True
            except BlobStoreError:
                retryable_error = (
                    "BLOB_TEMPORARY_FAILURE",
                    "The source blob could not be read temporarily.",
                )
            except DocumentParseError as exc:
                terminal_error = (exc.code, exc.message)
        except SQLAlchemyError as exc:
            logger.warning(
                "knowledge_ingestion_database_failure",
                extra={"job_id": str(job_id), "exception_type": type(exc).__name__},
            )
            retryable_error = (
                "DATABASE_TEMPORARY_FAILURE",
                "The ingestion worker encountered a temporary database failure.",
            )
        except Exception:
            logger.warning(
                "knowledge_ingestion_worker_error",
                extra={"job_id": str(job_id)},
                exc_info=True,
            )
            terminal_error = (
                "INGESTION_INTERNAL_ERROR",
                "The ingestion worker failed.",
            )
        finally:
            await _cancel_renewal(renewal_task)
            if terminal_error is not None:
                failure_code = terminal_error[0]
            elif retryable_error is not None:
                failure_code = retryable_error[0]
            try:
                if stale:
                    final_status = "stale"
                    failure_code = failure_code or "INGESTION_LEASE_LOST"
                else:
                    final_status = await _finalize_claim(
                        factory,
                        claim,
                        terminal_error=terminal_error,
                        retryable_error=retryable_error,
                        settings=settings,
                    )
            except Exception:
                final_status = "retrying"
                failure_code = failure_code or "DATABASE_TEMPORARY_FAILURE"
                raise
            finally:
                await _safe_trace_end(
                    trace_span,
                    attributes={
                        "workspace_id": str(claim.workspace_id),
                        "knowledge_base_id": str(claim.knowledge_base_id),
                        "document_revision_id": str(claim.document_revision_id),
                        "job_id": str(claim.id),
                        "stage": claim.stage,
                        "attempt_count": claim.attempt_count,
                        "chunk_count": chunk_count,
                        "point_count": point_count,
                        "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                        "status": final_status,
                        "failure_code": failure_code,
                    },
                    status="error" if final_status == "failed" else final_status,
                    failure_code=failure_code,
                )
    finally:
        if engine is not None:
            await engine.dispose()


@celery_app.task(
    bind=True,
    name="agenthub.process_knowledge_ingestion",
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def process_knowledge_ingestion(_task, job_id: str) -> None:
    try:
        parsed_job_id = UUID(job_id)
    except (AttributeError, TypeError, ValueError):
        # The broker input can be malformed. Do not retry it, log its value,
        # or guess a job id. Any real pending row is reconciled from the DB.
        logger.warning("knowledge_ingestion_invalid_delivery")
        return
    settings = get_settings()
    run_in_worker_runtime(
        lambda factory: _process_knowledge_ingestion(
            parsed_job_id,
            settings,
            indexing_factory=_production_indexing_components,
            trace_sink=ProductionTraceSink(),
            session_factory=factory,
        ),
        settings=settings,
    )


@celery_app.task(
    bind=True,
    name="agenthub.reconcile_knowledge_ingestion",
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def reconcile_knowledge_ingestion(_task) -> None:
    settings = get_settings()
    run_in_worker_runtime(
        lambda factory: _reconcile_knowledge_ingestion(settings, session_factory=factory),
        settings=settings,
    )


async def _reconcile_knowledge_ingestion(settings: Settings, *, session_factory=None) -> None:
    engine = None
    if session_factory is None:
        engine, factory = create_database(settings.database_url)
    else:
        factory = session_factory
    try:
        async with factory() as session:
            result = await reconcile_ingestion_jobs(
                session,
                queue=CeleryIngestionQueue(celery_app),
                settings=settings,
            )
            # Exhausted rows are terminal. Failed enqueue attempts stay pending.
            # Separate events keep both counts visible through the logging allowlist.
            if result.failed_job_ids:
                logger.warning(
                    "knowledge_ingestion_recovery_exhausted",
                    extra={"count": len(result.failed_job_ids)},
                )
            if result.enqueue_failures:
                logger.warning(
                    "knowledge_ingestion_recovery_pending",
                    extra={"count": len(result.enqueue_failures)},
                )
    finally:
        if engine is not None:
            await engine.dispose()


__all__ = [
    "process_knowledge_ingestion",
    "reconcile_knowledge_ingestion",
]
