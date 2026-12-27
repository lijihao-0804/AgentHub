"""Snapshot-scoped hybrid retrieval application service."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.context_selection import select_budgeted_records
from packages.knowledge.contracts import (
    DenseEmbedder,
    KnowledgeProviderError,
    KnowledgeRetriever,
    RerankCandidate,
    Reranker,
    RetrievalQuery,
    RetrievalResult,
    RetrievalStrategy,
    RetrievalTrace,
    RetrievalTraceResult,
    RetrievalTraceStage,
    RetrievedEvidence,
    SparseEncoder,
    SparseEncoding,
    VectorIndex,
    VectorScope,
    VectorSearchHit,
)
from packages.knowledge.evidence_plan import EvidenceProjectionError, assemble_evidence_plan
from packages.knowledge.evidence_records import (
    EvidenceAdmission,
    EvidenceTextBudget,
    evidence_record,
    evidence_reference,
)
from packages.knowledge.evidence_sentence import SentenceEvidenceReranker
from packages.knowledge.models import (
    Document,
    DocumentChunk,
    DocumentRevision,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
)
from packages.knowledge.snapshots import _content_hash, readable_snapshot_revision
from packages.observability import NoopTraceSink
from packages.observability.contracts import TraceSink, TraceSpan

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _FusedCandidate:
    chunk_id: str
    retrieval_score: float
    best_source_rank: int


def _uuid(value: str, *, field: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise AgentHubError("INVALID_RETRIEVAL_QUERY", f"The {field} is invalid.", 400) from None


async def _safe_span_start(
    sink: TraceSink,
    name: str,
    attributes: Mapping[str, Any],
) -> TraceSpan | None:
    try:
        return await sink.start_span(name, attributes)
    except Exception:
        logger.warning("knowledge_trace_start_failed", extra={"span": name})
        return None


async def _safe_span_end(
    span: TraceSpan | None,
    *,
    attributes: Mapping[str, Any],
    status: str = "ok",
    failure_code: str | None = None,
) -> None:
    if span is None:
        return
    try:
        await span.end(attributes=attributes, status=status, failure_code=failure_code)
    except Exception:
        logger.warning("knowledge_trace_end_failed")


def _payload_chunk_id(hit: VectorSearchHit) -> str | None:
    value = hit.payload.get("chunk_id")
    return value if isinstance(value, str) and value else None


def _ranked_hits(hits: tuple[VectorSearchHit, ...]) -> dict[str, tuple[int, float]]:
    ranked: dict[str, tuple[int, float]] = {}
    for rank, hit in enumerate(hits, start=1):
        chunk_id = _payload_chunk_id(hit)
        if chunk_id is None or not math.isfinite(hit.score):
            continue
        ranked.setdefault(chunk_id, (rank, hit.score))
    return ranked


def _trace_hits(
    hits: tuple[VectorSearchHit, ...], excluded: frozenset[str]
) -> tuple[RetrievalTraceResult, ...]:
    # Match the first finite hit used by RRF, retaining its original rank.
    return tuple(
        RetrievalTraceResult(chunk_id, rank, float(score))
        for chunk_id, (rank, score) in _ranked_hits(hits).items()
        if chunk_id not in excluded
    )


class _TracedAdmission(EvidenceAdmission):
    """Observe actual admission decisions without re-estimating a body or a projection."""

    def __init__(self, text_budget: EvidenceTextBudget | None) -> None:
        super().__init__(text_budget)
        self.outcomes: dict[str, str] = {}

    def record_skip_reason(self, record: Mapping, reason: str | None = None) -> str | None:
        reason = super().record_skip_reason(record, reason)
        self.outcomes[record["chunk_id"]] = reason or "admitted"
        return reason


def fuse_reciprocal_rank(
    dense_hits: tuple[VectorSearchHit, ...],
    sparse_hits: tuple[VectorSearchHit, ...],
    *,
    rrf_k: int = 60,
    candidate_top_k: int = 20,
) -> tuple[_FusedCandidate, ...]:
    dense = _ranked_hits(dense_hits)
    sparse = _ranked_hits(sparse_hits)
    fused: dict[str, tuple[float, int]] = {}
    for ranked in (dense, sparse):
        for chunk_id, (rank, _score) in ranked.items():
            score, best_rank = fused.get(chunk_id, (0.0, rank))
            fused[chunk_id] = (score + (1.0 / (rrf_k + rank)), min(best_rank, rank))
    ordered = sorted(
        (
            _FusedCandidate(chunk_id, score, best_rank)
            for chunk_id, (score, best_rank) in fused.items()
        ),
        key=lambda item: (-item.retrieval_score, item.best_source_rank, item.chunk_id),
    )
    return tuple(ordered[:candidate_top_k])


def _validate_positive_optional(value: int | None, *, field: str) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
        raise AgentHubError(
            "INVALID_RETRIEVAL_QUERY",
            f"Retrieval {field} must be a positive integer.",
            400,
        )


def _candidate_budgets(query: RetrievalQuery) -> tuple[int, int | None]:
    _validate_positive_optional(query.rerank_top_k, field="rerank_top_k")
    _validate_positive_optional(
        query.max_chunks_per_document,
        field="max_chunks_per_document",
    )
    rerank_top_k = query.candidate_top_k if query.rerank_top_k is None else query.rerank_top_k
    if rerank_top_k > query.candidate_top_k:
        raise AgentHubError(
            "INVALID_RETRIEVAL_QUERY",
            "Retrieval rerank_top_k must not exceed candidate_top_k.",
            400,
        )
    return rerank_top_k, query.max_chunks_per_document


def _validate_context_budget_bytes(value: int | None) -> None:
    if value is not None and (
        isinstance(value, bool) or not isinstance(value, int) or not 2 <= value <= 64_000
    ):
        raise AgentHubError(
            "INVALID_RETRIEVAL_QUERY",
            "Retrieval context_budget_bytes must be an integer from 2 to 64000.",
            400,
        )


def select_rerank_candidates(
    candidates: Sequence[_FusedCandidate],
    *,
    document_ids: Mapping[str, str],
    limit: int,
    max_chunks_per_document: int | None = None,
) -> tuple[_FusedCandidate, ...]:
    """Select hydrated candidates without changing their fusion order.

    Candidates missing from ``document_ids`` are not hydrated and therefore
    neither selected nor counted against any document's quota. The first pass
    enforces the optional per-document cap. ``max_chunks_per_document`` is a
    diversity quota for that first pass, not a hard ceiling: the second pass
    admits deferred chunks in their original fusion order until ``limit`` is
    full, so one document may still dominate when alternatives are missing.
    """

    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    if max_chunks_per_document is not None and (
        isinstance(max_chunks_per_document, bool)
        or not isinstance(max_chunks_per_document, int)
        or max_chunks_per_document < 1
    ):
        raise ValueError("max_chunks_per_document must be a positive integer")

    selected: set[str] = set()
    counts: dict[str, int] = {}
    if max_chunks_per_document is not None:
        for candidate in candidates:
            document_id = document_ids.get(candidate.chunk_id)
            if document_id is None or candidate.chunk_id in selected:
                continue
            count = counts.get(document_id, 0)
            if count >= max_chunks_per_document:
                continue
            if len(selected) >= limit:
                continue
            selected.add(candidate.chunk_id)
            counts[document_id] = count + 1

    if len(selected) < limit:
        for candidate in candidates:
            if len(selected) >= limit:
                break
            if candidate.chunk_id not in selected and candidate.chunk_id in document_ids:
                selected.add(candidate.chunk_id)

    result: list[_FusedCandidate] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate.chunk_id in selected and candidate.chunk_id not in seen:
            result.append(candidate)
            seen.add(candidate.chunk_id)
    return tuple(result)


class HybridKnowledgeRetriever(KnowledgeRetriever):
    def __init__(
        self,
        *,
        session: AsyncSession | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        dense_embedder: DenseEmbedder,
        sparse_encoder: SparseEncoder,
        reranker: Reranker,
        vector_index: VectorIndex,
        trace_sink: TraceSink | None = None,
        rrf_k: int = 60,
        min_rerank_score: float | None = None,
        superseded_rank_penalty: float = 0.0,
    ) -> None:
        if (session is None) == (session_factory is None):
            raise ValueError("provide exactly one of session or session_factory")
        if superseded_rank_penalty < 0:
            raise ValueError("superseded_rank_penalty must not be negative")
        self.session = session
        self.session_factory = session_factory
        self.dense_embedder = dense_embedder
        self.sparse_encoder = sparse_encoder
        self.reranker = reranker
        self.vector_index = vector_index
        self.trace_sink = trace_sink or NoopTraceSink()
        self.rrf_k = rrf_k
        self.min_rerank_score = min_rerank_score
        self.superseded_rank_penalty = superseded_rank_penalty

    @asynccontextmanager
    async def _db_session(self):
        if self.session is not None:
            yield self.session
            return
        assert self.session_factory is not None
        async with self.session_factory() as session:
            yield session

    async def _snapshot_scope(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        query: RetrievalQuery,
    ) -> tuple[UUID, UUID, tuple[str, ...]]:
        workspace_id = _uuid(context.workspace_id, field="workspace_id")
        knowledge_base_id = _uuid(query.knowledge_base_id, field="knowledge_base_id")
        snapshot_id = _uuid(query.knowledge_snapshot_id, field="knowledge_snapshot_id")
        snapshot = await session.scalar(
            select(KnowledgeSnapshot).where(
                KnowledgeSnapshot.id == snapshot_id,
                KnowledgeSnapshot.workspace_id == workspace_id,
                KnowledgeSnapshot.knowledge_base_id == knowledge_base_id,
            )
        )
        if snapshot is None:
            raise AgentHubError("SNAPSHOT_NOT_FOUND", "The knowledge snapshot was not found.", 404)
        revision_query = (
            select(KnowledgeSnapshotItem.document_revision_id)
            .join(
                Document,
                (Document.id == KnowledgeSnapshotItem.document_id)
                & (Document.workspace_id == KnowledgeSnapshotItem.workspace_id)
                & (Document.knowledge_base_id == KnowledgeSnapshotItem.knowledge_base_id),
            )
            .where(
                KnowledgeSnapshotItem.workspace_id == workspace_id,
                KnowledgeSnapshotItem.snapshot_id == snapshot_id,
                KnowledgeSnapshotItem.knowledge_base_id == knowledge_base_id,
            )
            .order_by(KnowledgeSnapshotItem.document_id, KnowledgeSnapshotItem.document_revision_id)
        )
        title_match = None
        if query.document_title is not None:
            title = (
                query.document_title.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            title_match = Document.name.ilike(f"%{title}%", escape="\\")
        # Verify every frozen member. Permission to *use* each revision can
        # change after publication without changing the original membership.
        eligible = readable_snapshot_revision(KnowledgeSnapshotItem)
        if title_match is not None:
            eligible = and_(eligible, title_match)
        if query.expected_snapshot_hash is not None:
            # Verify the exact membership used for recall, including nonmatching
            # titles. A separate preflight read could observe a different set.
            rows = list(
                await session.execute(
                    revision_query.with_only_columns(
                        KnowledgeSnapshotItem.document_id,
                        KnowledgeSnapshotItem.document_revision_id,
                        eligible,
                    )
                )
            )
            if (
                snapshot.content_hash != query.expected_snapshot_hash
                or _content_hash(
                    knowledge_base_id,
                    [(doc, rev) for doc, rev, _ in rows],
                    schema_version=snapshot.snapshot_schema_version,
                )
                != query.expected_snapshot_hash
            ):
                raise AgentHubError(
                    "KNOWLEDGE_SNAPSHOT_INCONSISTENT",
                    "The knowledge snapshot membership is inconsistent.",
                    500,
                )
            return (
                workspace_id,
                knowledge_base_id,
                tuple(sorted(str(rev) for _, rev, matches in rows if matches)),
            )
        revision_query = revision_query.where(eligible)
        revision_ids = tuple(str(item) for item in await session.scalars(revision_query))
        return workspace_id, knowledge_base_id, revision_ids

    async def _load_chunks(
        self,
        session: AsyncSession,
        *,
        snapshot_id: UUID,
        workspace_id: UUID,
        knowledge_base_id: UUID,
        revision_ids: tuple[str, ...],
        chunk_ids: set[str],
        excluded_chunk_ids: tuple[str, ...] = (),
        ids_only: bool = False,
    ) -> dict[str, tuple[DocumentChunk, Document, DocumentRevision]]:
        if not revision_ids or not chunk_ids:
            return {}
        stmt = (
            select(DocumentChunk, Document, DocumentRevision)
            .join(
                Document,
                (Document.id == DocumentChunk.document_id)
                & (Document.workspace_id == DocumentChunk.workspace_id)
                & (Document.knowledge_base_id == DocumentChunk.knowledge_base_id),
            )
            .join(
                DocumentRevision,
                (DocumentRevision.id == DocumentChunk.document_revision_id)
                & (DocumentRevision.document_id == DocumentChunk.document_id)
                & (DocumentRevision.workspace_id == DocumentChunk.workspace_id)
                & (DocumentRevision.knowledge_base_id == DocumentChunk.knowledge_base_id),
            )
            .join(
                KnowledgeSnapshotItem,
                (KnowledgeSnapshotItem.workspace_id == DocumentChunk.workspace_id)
                & (KnowledgeSnapshotItem.knowledge_base_id == DocumentChunk.knowledge_base_id)
                & (KnowledgeSnapshotItem.document_id == DocumentChunk.document_id)
                & (
                    KnowledgeSnapshotItem.document_revision_id == DocumentChunk.document_revision_id
                ),
            )
            .where(
                DocumentChunk.workspace_id == workspace_id,
                DocumentChunk.knowledge_base_id == knowledge_base_id,
                DocumentChunk.chunk_id.in_(chunk_ids),
                (~DocumentChunk.chunk_id.in_(excluded_chunk_ids) if excluded_chunk_ids else True),
                KnowledgeSnapshotItem.workspace_id == workspace_id,
                KnowledgeSnapshotItem.knowledge_base_id == knowledge_base_id,
                KnowledgeSnapshotItem.snapshot_id == snapshot_id,
                readable_snapshot_revision(DocumentChunk),
            )
        )
        if ids_only:
            stmt = stmt.options(
                load_only(DocumentChunk.chunk_id),
                load_only(Document.id),
                load_only(DocumentRevision.id),
            )
        result = await session.execute(stmt)
        allowed = set(revision_ids)
        return {
            chunk.chunk_id: (chunk, document, revision)
            for chunk, document, revision in result
            if str(revision.id) in allowed
        }

    def _fuse_candidates(
        self,
        query: RetrievalQuery,
        scope: VectorScope,
        dense_query: tuple[float, ...],
        sparse_query: SparseEncoding,
        dense_hits: tuple[VectorSearchHit, ...],
        sparse_hits: tuple[VectorSearchHit, ...],
    ) -> tuple[_FusedCandidate, ...]:
        """Select the passage pool before scoped hydration and reranking."""
        return fuse_reciprocal_rank(
            dense_hits, sparse_hits, rrf_k=self.rrf_k, candidate_top_k=query.candidate_top_k
        )

    async def retrieve_with_trace(
        self,
        context: WorkspaceExecutionContext,
        query: RetrievalQuery,
        *,
        text_budget: EvidenceTextBudget | None = None,
    ) -> RetrievalResult:
        if "knowledge_run" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
        if (
            min(
                query.dense_top_k,
                query.sparse_top_k,
                query.candidate_top_k,
                query.final_top_k,
            )
            < 1
        ):
            raise AgentHubError(
                "INVALID_RETRIEVAL_QUERY",
                "Retrieval limits must be positive.",
                400,
            )
        try:
            strategy = RetrievalStrategy(query.strategy)
        except ValueError:
            raise AgentHubError(
                "INVALID_RETRIEVAL_QUERY", "The retrieval strategy is invalid.", 400
            ) from None
        if query.rerank_method is not None and (
            query.rerank_method != "sentence_evidence_v1"
            or strategy != RetrievalStrategy.HYBRID_RERANK
        ):
            raise AgentHubError("INVALID_RETRIEVAL_QUERY", "The reranking method is invalid.", 400)
        sentence_metadata = {}
        rerank_top_k, max_chunks_per_document = _candidate_budgets(query)
        _validate_context_budget_bytes(query.context_budget_bytes)
        if query.evidence_projection is not None and (
            query.evidence_projection != "compact_v1"
            or query.context_budget_bytes is None
            or query.final_top_k > 10
            or query.candidate_top_k > 100
        ):
            raise AgentHubError(
                "INVALID_RETRIEVAL_QUERY", "The evidence projection is invalid.", 400
            )

        started = time.perf_counter()
        async with self._db_session() as session:
            workspace_id, knowledge_base_id, revision_ids = await self._snapshot_scope(
                session, context, query
            )
        snapshot_span = await _safe_span_start(
            self.trace_sink,
            "knowledge.retrieve",
            {"snapshot_id": query.knowledge_snapshot_id},
        )
        if not revision_ids:
            total_latency_ms = round((time.perf_counter() - started) * 1000, 3)
            await _safe_span_end(
                snapshot_span,
                attributes={
                    "snapshot_id": query.knowledge_snapshot_id,
                    "dense_result_count": 0,
                    "sparse_result_count": 0,
                    "recalled_count": 0,
                    "final_count": 0,
                    "admitted_document_count": 0,
                    "dropped_budget": 0,
                    "dropped_overlap": 0,
                    "dropped_count_limit": 0,
                    "dropped_selection_limit": 0,
                    "not_hydrated": 0,
                    "dropped_below_floor": 0,
                    "fusion_candidate_count": 0,
                    "rerank_input_count": 0,
                    "rerank_output_count": 0,
                    "selection_latency_ms": 0,
                    "total_latency_ms": total_latency_ms,
                },
            )
            empty_stage = RetrievalTraceStage(latency_ms=0, results=())
            return RetrievalResult(
                evidence=(),
                trace=RetrievalTrace(
                    snapshot_id=query.knowledge_snapshot_id,
                    dense=empty_stage,
                    sparse=empty_stage,
                    fusion=RetrievalTraceStage(
                        0,
                        (),
                        {
                            "recalled_count": 0,
                            "candidate_outcomes": [],
                            "rerank_order": [],
                            "admitted_ranks": [],
                            "admitted_document_count": 0,
                        },
                    ),
                    rerank=empty_stage,
                    total_latency_ms=total_latency_ms,
                ),
            )

        scope = VectorScope(
            workspace_id=str(workspace_id),
            knowledge_base_id=str(knowledge_base_id),
            document_revision_ids=revision_ids,
            excluded_chunk_ids=query.excluded_chunk_ids,
        )
        # Keep the delivered search pushed down to the index while retaining a
        # bounded receipt of matching excluded candidates. Both scopes carry
        # the same tenant, knowledge-base, snapshot revision, and title
        # constraints. The unfiltered scope is used only for the count and is
        # never hydrated or returned.
        receipt_scope = VectorScope(
            workspace_id=scope.workspace_id,
            knowledge_base_id=scope.knowledge_base_id,
            document_revision_ids=scope.document_revision_ids,
        )
        rerank_span: TraceSpan | None = None
        stage = "index_coverage"
        try:
            validate = getattr(type(self.vector_index), "validate_revision_coverage", None)
            if validate is not None:
                await asyncio.to_thread(validate, self.vector_index, receipt_scope)
            stage = "dense"

            async def dense_recall() -> tuple[
                tuple[float, ...],
                tuple[VectorSearchHit, ...],
                tuple[VectorSearchHit, ...],
                float,
            ]:
                started_at = time.perf_counter()
                dense_query = await asyncio.to_thread(self.dense_embedder.embed_query, query.text)
                dense_hits = await asyncio.to_thread(
                    self.vector_index.dense_search,
                    dense_query,
                    scope=scope,
                    limit=query.dense_top_k,
                )
                receipt_hits = ()
                if query.excluded_chunk_ids:
                    receipt_hits = await asyncio.to_thread(
                        self.vector_index.dense_search,
                        dense_query,
                        scope=receipt_scope,
                        limit=query.dense_top_k,
                    )
                return (
                    dense_query,
                    dense_hits,
                    receipt_hits,
                    (time.perf_counter() - started_at) * 1000,
                )

            async def sparse_recall() -> tuple[
                SparseEncoding,
                tuple[VectorSearchHit, ...],
                tuple[VectorSearchHit, ...],
                float,
            ]:
                started_at = time.perf_counter()
                sparse_query = await asyncio.to_thread(self.sparse_encoder.encode_query, query.text)
                sparse_hits = await asyncio.to_thread(
                    self.vector_index.sparse_search,
                    sparse_query,
                    scope=scope,
                    limit=query.sparse_top_k,
                )
                receipt_hits = ()
                if query.excluded_chunk_ids:
                    receipt_hits = await asyncio.to_thread(
                        self.vector_index.sparse_search,
                        sparse_query,
                        scope=receipt_scope,
                        limit=query.sparse_top_k,
                    )
                return (
                    sparse_query,
                    sparse_hits,
                    receipt_hits,
                    (time.perf_counter() - started_at) * 1000,
                )

            if strategy is RetrievalStrategy.DENSE:
                dense_query, dense_hits, dense_receipt_hits, dense_latency_ms = await dense_recall()
                sparse_query = SparseEncoding((), ())
                sparse_hits = ()
                sparse_receipt_hits = ()
                sparse_latency_ms = 0.0
            else:
                dense_result, sparse_result = await asyncio.gather(
                    dense_recall(), sparse_recall(), return_exceptions=True
                )
                for branch, recall_result in (("dense", dense_result), ("sparse", sparse_result)):
                    if isinstance(recall_result, BaseException):
                        stage = branch
                        raise recall_result
                dense_query, dense_hits, dense_receipt_hits, dense_latency_ms = dense_result
                sparse_query, sparse_hits, sparse_receipt_hits, sparse_latency_ms = sparse_result

            fusion_latency_ms = 0.0
            if strategy is RetrievalStrategy.DENSE:
                fused = tuple(
                    _FusedCandidate(chunk_id, float(score), rank)
                    for chunk_id, (rank, score) in _ranked_hits(dense_hits).items()
                )[: query.candidate_top_k]
            else:
                stage = "fusion"
                fusion_started = time.perf_counter()
                fused = self._fuse_candidates(
                    query, scope, dense_query, sparse_query, dense_hits, sparse_hits
                )
                fusion_latency_ms = (time.perf_counter() - fusion_started) * 1000
            excluded = frozenset(query.excluded_chunk_ids)
            # SQL already excludes these IDs. Redact them from earlier trace
            # stages too, without changing RRF scores or refilling its cut.
            if excluded:
                fused = tuple(item for item in fused if item.chunk_id not in excluded)
            fusion_trace_results = (
                ()
                if strategy is RetrievalStrategy.DENSE
                else tuple(
                    RetrievalTraceResult(item.chunk_id, rank, item.retrieval_score)
                    for rank, item in enumerate(fused, start=1)
                )
            )
            excluded_match_count = 0
            if query.excluded_chunk_ids:
                if strategy is RetrievalStrategy.DENSE:
                    receipt_fused = tuple(
                        _FusedCandidate(chunk_id, float(score), rank)
                        for chunk_id, (rank, score) in _ranked_hits(dense_receipt_hits).items()
                    )[: query.candidate_top_k]
                else:
                    receipt_fused = self._fuse_candidates(
                        query,
                        receipt_scope,
                        dense_query,
                        sparse_query,
                        dense_receipt_hits,
                        sparse_receipt_hits,
                    )
                excluded_match_count = len(
                    {
                        item.chunk_id
                        for item in receipt_fused
                        if item.chunk_id in query.excluded_chunk_ids
                    }
                )
            async with self._db_session() as session:
                chunk_map = await self._load_chunks(
                    session,
                    snapshot_id=UUID(query.knowledge_snapshot_id),
                    workspace_id=workspace_id,
                    knowledge_base_id=knowledge_base_id,
                    revision_ids=revision_ids,
                    chunk_ids={item.chunk_id for item in fused},
                    excluded_chunk_ids=query.excluded_chunk_ids,
                )
            candidates = tuple(
                RerankCandidate(item.chunk_id, chunk_map[item.chunk_id][0].text)
                for item in fused
                if item.chunk_id in chunk_map
            )
            hydrated_candidate_count = len(candidates)
            selected_fused = fused
            selection_trace: RetrievalTraceStage | None = None
            selection_latency_ms = 0.0
            rerank_latency_ms = 0.0
            rerank_trace_results: tuple[RetrievalTraceResult, ...] = ()
            fused_by_chunk = {item.chunk_id: item for item in fused}
            if strategy is RetrievalStrategy.HYBRID_RERANK:
                selection_started = time.perf_counter()
                selected_fused = select_rerank_candidates(
                    fused,
                    document_ids={
                        item.chunk_id: str(chunk_map[item.chunk_id][1].id)
                        for item in fused
                        if item.chunk_id in chunk_map
                    },
                    limit=rerank_top_k,
                    max_chunks_per_document=max_chunks_per_document,
                )
                selected_ids = {item.chunk_id for item in selected_fused}
                candidates = tuple(
                    candidate for candidate in candidates if candidate.chunk_id in selected_ids
                )
                selection_latency_ms = (time.perf_counter() - selection_started) * 1000
                selection_trace = RetrievalTraceStage(
                    latency_ms=round(selection_latency_ms, 3),
                    results=tuple(
                        RetrievalTraceResult(item.chunk_id, rank, item.retrieval_score)
                        for rank, item in enumerate(selected_fused, start=1)
                    ),
                )
                stage = "rerank"
                rerank_span = await _safe_span_start(
                    self.trace_sink,
                    "knowledge.rerank",
                    {
                        "snapshot_id": query.knowledge_snapshot_id,
                        "candidate_count": hydrated_candidate_count,
                        "rerank_input_count": len(candidates),
                    },
                )
                rerank_started = time.perf_counter()
                rerank_scores = await asyncio.to_thread(
                    self.reranker.rerank,
                    query.text,
                    candidates,
                )
                if len(rerank_scores) != len(candidates) or not all(
                    math.isfinite(score) for score in rerank_scores
                ):
                    raise KnowledgeProviderError(
                        "INVALID_RERANK_RESULT",
                        "The reranker returned an invalid result.",
                    )
                if query.rerank_method == "sentence_evidence_v1":
                    sentence_metadata["rerank_method"] = query.rerank_method
                    try:
                        rows = await asyncio.to_thread(
                            SentenceEvidenceReranker(self.reranker).inspect_with_whole,
                            query.text,
                            candidates,
                            rerank_scores,
                        )
                        rerank_scores = tuple(row.score for row in rows)
                        sentence_metadata["sentence_windows"] = sum(
                            len(row.windows) for row in rows
                        )
                    except (KnowledgeProviderError, ValueError) as exc:
                        # Only the additional local scoring stage falls back. Invalid
                        # baseline scores and all retrieval/auth errors still propagate.
                        code = getattr(exc, "code", None)
                        sentence_metadata["rerank_fallback"] = (
                            code
                            if code
                            in (
                                "LOCAL_INFERENCE_FAILED",
                                "RERANKER_UNAVAILABLE",
                                "RERANKER_LOAD_FAILED",
                                "RERANKER_INFERENCE_FAILED",
                            )
                            else "INVALID_RERANK_RESULT"
                        )
                rerank_latency_ms = (time.perf_counter() - rerank_started) * 1000
                # The supersession penalty is applied before the final count
                # ceiling: the point is to change which chunks win the slots,
                # not to reorder the ones that already won. A superseded
                # document can still be returned -- "what did the old policy
                # say" is a legitimate question -- it just has to out-score the
                # live one by more than the penalty.
                if self.superseded_rank_penalty:
                    rerank_scores = tuple(
                        score - self.superseded_rank_penalty
                        if chunk_map[candidate.chunk_id][1].superseded_by_document_id is not None
                        else score
                        for candidate, score in zip(candidates, rerank_scores, strict=True)
                    )
                ranked = sorted(
                    zip(candidates, rerank_scores, strict=True),
                    key=lambda item: (
                        -item[1],
                        -fused_by_chunk[item[0].chunk_id].retrieval_score,
                        item[0].chunk_id,
                    ),
                )
                # The trace keeps its historical shape: the full ranked pool
                # with an opted-in byte budget (so the trace shows everything
                # considered for backfill), the final_top_k-sized cut without
                # one. The evidence pool below always starts from the full
                # ranked list so dedup can backfill deferred records.
                trace_pool = (
                    ranked
                    if query.context_budget_bytes is not None
                    else ranked[: query.final_top_k]
                )
                rerank_trace_results = tuple(
                    RetrievalTraceResult(candidate.chunk_id, rank, float(rerank_score))
                    for rank, (candidate, rerank_score) in enumerate(trace_pool, start=1)
                )
            else:
                ranked = [(candidate, None) for candidate in candidates]
            # The floor is applied *after* ranking, and only where a rerank
            # score exists: the fusion score is an RRF rank statistic on an
            # unrelated scale, so the same number would mean nothing there.
            # ``rerank_trace_results`` above is deliberately left pre-floor.
            # It is also pre-budget, pre-dedup and pre-count-ceiling so the
            # trace shows the full ranked pool considered for backfill.
            floor = (
                query.min_rerank_score
                if query.min_rerank_score is not None
                else self.min_rerank_score
            )
            reranked = strategy is RetrievalStrategy.HYBRID_RERANK
            positions = {item.chunk_id: i for i, item in enumerate(fused, 1)}
            rerank_order = [positions[item.chunk_id] for item, _ in ranked] if reranked else []
            dropped_below_floor = 0
            if floor is not None:
                kept = [item for item in ranked if item[1] is None or item[1] >= floor]
                dropped_below_floor = len(ranked) - len(kept)
                ranked = kept
            ranked_evidence: list[RetrievedEvidence] = []
            for candidate, rerank_score in ranked:
                chunk, document, revision = chunk_map[candidate.chunk_id]
                superseded_by = document.superseded_by_document_id
                ranked_evidence.append(
                    RetrievedEvidence(
                        document_id=str(document.id),
                        document_revision_id=str(revision.id),
                        chunk_id=chunk.chunk_id,
                        source=f"document:{document.id}/revision:{revision.id}",
                        locator=dict(chunk.locator),
                        text=chunk.text,
                        retrieval_score=fused_by_chunk[chunk.chunk_id].retrieval_score,
                        rerank_score=rerank_score,
                        metadata={
                            "ordinal": chunk.ordinal,
                            "normalized_content_hash": chunk.normalized_content_hash,
                            # Lifecycle travels with the evidence because the
                            # model is the last reader that can act on it: a
                            # chunk carries no hint that its document was
                            # replaced, and ranking alone cannot decide that a
                            # superseded document is the wrong answer.
                            "document_name": document.name,
                            "effective_date": (
                                document.effective_date.isoformat()
                                if document.effective_date is not None
                                else None
                            ),
                            "superseded": superseded_by is not None,
                            "superseded_by_document_id": (
                                str(superseded_by) if superseded_by is not None else None
                            ),
                        },
                    )
                )
            # Only delivered records cover source text. Keep the ranked pool available
            # until the consumer's byte/body budget and count limit are applied.
            context_selection_metadata: dict[str, Any] | None = None
            admission = _TracedAdmission(text_budget)
            if query.context_budget_bytes is None:
                evidence = []
                for item in ranked_evidence:
                    if len(evidence) >= query.final_top_k:
                        admission.outcomes[item.chunk_id] = "count_limit"
                        continue
                    reason = admission.skip_reason(
                        item.document_revision_id, item.locator, item.text
                    )
                    admission.outcomes[item.chunk_id] = reason or "admitted"
                    if reason is None:
                        evidence.append(item)
            else:
                if query.evidence_projection == "compact_v1":
                    plan = assemble_evidence_plan(
                        [
                            evidence_record(item, snapshot_id=query.knowledge_snapshot_id)
                            for item in ranked_evidence
                        ],
                        [
                            evidence_reference(
                                item,
                                snapshot_id=query.knowledge_snapshot_id,
                                knowledge_base_id=query.knowledge_base_id,
                            )
                            for item in ranked_evidence
                        ],
                        budget=query.context_budget_bytes,
                        estimator=lambda text: len(text.encode("utf-8")),
                        citation_prefix="R00001E",
                        raise_on_invalid=True,
                        max_items=query.final_top_k,
                        evidence_admission=admission,
                    )
                    if plan is None:
                        selected_records = ()
                        selected_bytes = 0
                    else:
                        selected_records = tuple(
                            value["record"] for value in plan.registry.values()
                        )
                        selected_bytes = len(
                            json.dumps(
                                plan.payload,
                                ensure_ascii=False,
                                sort_keys=True,
                                separators=(",", ":"),
                                allow_nan=False,
                            ).encode("utf-8")
                        )
                else:
                    selected_records = select_budgeted_records(
                        [asdict(item) for item in ranked_evidence],
                        max_bytes=query.context_budget_bytes,
                        max_items=query.final_top_k,
                        evidence_admission=admission,
                    )
                    selected_bytes = len(
                        json.dumps(
                            list(selected_records),
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        ).encode("utf-8")
                    )
                selected_ids = {record["chunk_id"] for record in selected_records}
                evidence = [item for item in ranked_evidence if item.chunk_id in selected_ids]
                context_selection_metadata = {
                    "limit": query.context_budget_bytes,
                    "before": len(ranked_evidence),
                    "after_overlap_dedup": len(ranked_evidence) - admission.dropped_overlaps,
                    "after": len(evidence),
                    "bytes": selected_bytes,
                }
                if query.evidence_projection == "compact_v1":
                    context_selection_metadata["projection"] = "rag_view_v1"
            retrieval_receipt_metadata = (
                {"excluded_match_count": excluded_match_count} if query.excluded_chunk_ids else {}
            )
            dense_trace = _trace_hits(dense_hits, excluded)
            sparse_trace = _trace_hits(sparse_hits, excluded)
            selected = {item.chunk_id for item in candidates}
            # Positions are 1-based in fusion.results (the distinct dense prefix for
            # DENSE). Never copy text, identifiers or unfiltered receipt hits here.
            outcomes = [
                "not_hydrated"
                if item.chunk_id not in chunk_map
                else "selection_limit"
                if item.chunk_id not in selected
                else admission.outcomes.get(item.chunk_id, "below_floor")
                for item in fused
            ]
            flow = {
                "recalled_count": len({hit.chunk_id for hit in (*dense_trace, *sparse_trace)}),
                "candidate_outcomes": outcomes,
                "rerank_order": rerank_order,
                "admitted_ranks": [positions[item.chunk_id] for item in evidence],
                "admitted_document_count": len({item.document_id for item in evidence}),
            }
            if rerank_span is not None:
                await _safe_span_end(
                    rerank_span,
                    attributes={
                        "snapshot_id": query.knowledge_snapshot_id,
                        "candidate_count": hydrated_candidate_count,
                        "rerank_input_count": len(candidates),
                        "final_count": len(evidence),
                        "latency_ms": round(rerank_latency_ms, 3),
                        "selection_latency_ms": round(selection_latency_ms, 3),
                    },
                )
                rerank_span = None
            # A remote reranker can outlive the authorization checked before it.
            # Recheck only the delivered chunk IDs. Never return a partial set
            # carrying a proof or rank computed over now-withdrawn evidence.
            if evidence:
                selected = {item.chunk_id for item in evidence}
                async with self._db_session() as session:
                    current = await self._load_chunks(
                        session,
                        snapshot_id=UUID(query.knowledge_snapshot_id),
                        workspace_id=workspace_id,
                        knowledge_base_id=knowledge_base_id,
                        revision_ids=tuple({item.document_revision_id for item in evidence}),
                        chunk_ids=selected,
                        ids_only=True,
                    )
                if not selected.issubset(current):
                    raise KnowledgeProviderError(
                        "KNOWLEDGE_EVIDENCE_WITHDRAWN", "Source unavailable."
                    )
                if query.validate_entity_pool:
                    from packages.knowledge.authorized_chains import (
                        CheckedPool,
                        verify_checked_pool,
                    )

                    try:
                        verify_checked_pool(
                            context,
                            query,
                            tuple(evidence),
                            CheckedPool(
                                context,
                                query,
                                scope,
                                query.knowledge_snapshot_id,
                                chunk_map,
                                current,
                            ),
                        )
                    except (PermissionError, ValueError):
                        raise KnowledgeProviderError(
                            "KNOWLEDGE_EVIDENCE_WITHDRAWN", "Source unavailable."
                        ) from None
            total_latency_ms = (time.perf_counter() - started) * 1000
            await _safe_span_end(
                snapshot_span,
                attributes={
                    "snapshot_id": query.knowledge_snapshot_id,
                    "dense_latency_ms": round(dense_latency_ms, 3),
                    "dense_result_count": len(dense_trace),
                    "sparse_latency_ms": round(sparse_latency_ms, 3),
                    "sparse_result_count": len(sparse_trace),
                    "recalled_count": flow["recalled_count"],
                    "fusion_latency_ms": round(fusion_latency_ms, 3),
                    "fusion_candidate_count": len(fused),
                    "selection_latency_ms": round(selection_latency_ms, 3),
                    "rerank_latency_ms": round(rerank_latency_ms, 3),
                    "rerank_input_count": len(candidates) if reranked else 0,
                    "rerank_output_count": len(rerank_order),
                    "final_count": len(evidence),
                    "admitted_document_count": flow["admitted_document_count"],
                    "dropped_budget": outcomes.count("budget"),
                    "dropped_overlap": outcomes.count("overlap"),
                    "dropped_count_limit": outcomes.count("count_limit"),
                    "dropped_selection_limit": outcomes.count("selection_limit"),
                    "not_hydrated": outcomes.count("not_hydrated"),
                    **sentence_metadata,
                    "dropped_below_floor": dropped_below_floor,
                    "context_budget_bytes": query.context_budget_bytes,
                    "context_selection_before": (
                        context_selection_metadata["before"]
                        if context_selection_metadata is not None
                        else None
                    ),
                    "context_selection_after": (
                        context_selection_metadata["after"]
                        if context_selection_metadata is not None
                        else None
                    ),
                    "context_selection_bytes": (
                        context_selection_metadata["bytes"]
                        if context_selection_metadata is not None
                        else None
                    ),
                    "total_latency_ms": round(total_latency_ms, 3),
                },
            )
            return RetrievalResult(
                evidence=tuple(evidence),
                trace=RetrievalTrace(
                    snapshot_id=query.knowledge_snapshot_id,
                    dense=RetrievalTraceStage(
                        latency_ms=round(dense_latency_ms, 3),
                        results=dense_trace,
                    ),
                    sparse=RetrievalTraceStage(
                        latency_ms=round(sparse_latency_ms, 3),
                        results=sparse_trace,
                    ),
                    fusion=RetrievalTraceStage(
                        latency_ms=round(fusion_latency_ms, 3),
                        results=fusion_trace_results,
                        metadata=flow,
                    ),
                    rerank=RetrievalTraceStage(
                        latency_ms=round(rerank_latency_ms, 3),
                        results=rerank_trace_results,
                        metadata={
                            **(context_selection_metadata or {}),
                            **sentence_metadata,
                            **retrieval_receipt_metadata,
                        }
                        or None,
                    ),
                    total_latency_ms=round(total_latency_ms, 3),
                    dropped_below_floor=dropped_below_floor,
                    selection=selection_trace,
                ),
            )
        except (KnowledgeProviderError, EvidenceProjectionError) as exc:
            await _safe_span_end(
                rerank_span,
                attributes={"snapshot_id": query.knowledge_snapshot_id},
                status="error",
                failure_code=exc.code,
            )
            rerank_span = None
            await _safe_span_end(
                snapshot_span,
                attributes={"snapshot_id": query.knowledge_snapshot_id},
                status="error",
                failure_code=exc.code,
            )
            if isinstance(exc, EvidenceProjectionError):
                raise
            if exc.code == "KNOWLEDGE_EVIDENCE_WITHDRAWN":
                raise AgentHubError(
                    exc.code, "Selected evidence is no longer available.", 403
                ) from None
            if exc.code == "KNOWLEDGE_REINDEX_REQUIRED":
                raise AgentHubError(
                    exc.code, "Reindex the snapshot for the selected retrieval profile.", 503
                ) from None
            raise AgentHubError(
                "KNOWLEDGE_INDEX_UNAVAILABLE",
                "The knowledge index is unavailable.",
                503,
            ) from None
        except Exception:
            # Unexpected adapter exceptions can contain queries and document text.
            logger.error(
                "knowledge_retrieval_failed",
                extra={
                    "snapshot_id": query.knowledge_snapshot_id,
                    "stage": stage,
                },
            )
            await _safe_span_end(
                rerank_span,
                attributes={"snapshot_id": query.knowledge_snapshot_id},
                status="error",
                failure_code="RERANKER_INFERENCE_FAILED",
            )
            rerank_span = None
            await _safe_span_end(
                snapshot_span,
                attributes={"snapshot_id": query.knowledge_snapshot_id},
                status="error",
                failure_code="KNOWLEDGE_INDEX_UNAVAILABLE",
            )
            raise AgentHubError(
                "KNOWLEDGE_INDEX_UNAVAILABLE",
                "The knowledge index is unavailable.",
                503,
            ) from None

    async def retrieve(
        self,
        context: WorkspaceExecutionContext,
        query: RetrievalQuery,
    ) -> list[RetrievedEvidence]:
        result = await self.retrieve_with_trace(context, query)
        return list(result.evidence)


@dataclass(frozen=True)
class RetrievalRanking:
    """Version-one ranking defaults for manifests predating an explicit binding."""

    rrf_k: int = 60
    min_rerank_score: float | None = None
    superseded_rank_penalty: float = 0.0

    @classmethod
    def from_variant_metadata(cls, metadata: Mapping[str, Any]) -> RetrievalRanking:
        # The variant and the experiment both hash this object. An absent
        # profile means V1 defaults, never the current worker environment.
        if "retrieval_ranking_v1" not in metadata:
            return cls()
        profile = metadata["retrieval_ranking_v1"]
        if isinstance(profile, Mapping) and set(profile) == {
            "rrf_k",
            "min_rerank_score",
            "superseded_rank_penalty",
        }:
            k = profile["rrf_k"]
            floor = profile["min_rerank_score"]
            penalty = profile["superseded_rank_penalty"]
            if (
                type(k) is int
                and 1 <= k <= 10_000
                and (floor is None or (type(floor) in (int, float) and -100 <= floor <= 100))
                and type(penalty) in (int, float)
                and 0 <= penalty <= 100
            ):
                return cls(k, floor, penalty)
        raise AgentHubError("EVALUATION_PLAN_INVALID", "Invalid frozen retrieval ranking.", 409)


class SessionScopedKnowledgeRetriever(KnowledgeRetriever):
    """Stateless facade that creates a short-lived DB session per retrieval."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        components,
        trace_sink: TraceSink | None = None,
        rrf_k: int = 60,
        min_rerank_score: float | None = None,
        superseded_rank_penalty: float = 0.0,
        ranking_provider: Callable[[], RetrievalRanking] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.components = components
        self.trace_sink = trace_sink
        self.rrf_k = rrf_k
        self.min_rerank_score = min_rerank_score
        self.superseded_rank_penalty = superseded_rank_penalty
        self.ranking_provider = ranking_provider

    async def retrieve_with_trace(
        self,
        context: WorkspaceExecutionContext,
        query: RetrievalQuery,
    ) -> RetrievalResult:
        ranking = self.ranking_provider() if self.ranking_provider else self
        return await HybridKnowledgeRetriever(
            session_factory=self.session_factory,
            dense_embedder=self.components.dense,
            sparse_encoder=self.components.sparse,
            reranker=self.components.reranker,
            vector_index=self.components.index,
            trace_sink=self.trace_sink,
            rrf_k=ranking.rrf_k,
            min_rerank_score=ranking.min_rerank_score,
            superseded_rank_penalty=ranking.superseded_rank_penalty,
        ).retrieve_with_trace(context, query)

    async def retrieve(
        self,
        context: WorkspaceExecutionContext,
        query: RetrievalQuery,
    ) -> list[RetrievedEvidence]:
        result = await self.retrieve_with_trace(context, query)
        return list(result.evidence)


__all__ = [
    "HybridKnowledgeRetriever",
    "RetrievalRanking",
    "SessionScopedKnowledgeRetriever",
    "fuse_reciprocal_rank",
    "select_rerank_candidates",
]
