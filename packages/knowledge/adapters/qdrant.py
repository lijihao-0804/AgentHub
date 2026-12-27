"""Qdrant adapter; Qdrant SDK types do not cross this module boundary."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from itertools import batched
from threading import Condition
from typing import Any
from uuid import UUID

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from packages.knowledge.contracts import (
    KnowledgeProviderError,
    SparseEncoding,
    VectorRecord,
    VectorScope,
    VectorSearchHit,
)
from packages.knowledge.vector_gc import PAGE_SIZE, Cursor, VectorIdentity, VectorPage
from packages.observability.instrumentation import qdrant_span

_REVISION_BATCH_SIZE = 512
_KEYWORD_FIELDS = (
    "workspace_id",
    "knowledge_base_id",
    "document_revision_id",
    "document_title",
    "chunk_id",
)


class QdrantVectorIndex:
    def __init__(
        self,
        *,
        url: str,
        collection_name: str,
        dense_vector_size: int,
        timeout_seconds: float = 10,
        client: QdrantClient | None = None,
        require_revision_coverage: bool = False,
    ) -> None:
        self.collection_name = collection_name
        self.dense_vector_size = dense_vector_size
        self._url = url
        self._timeout = float(timeout_seconds)
        self._client = client
        self.require_revision_coverage = require_revision_coverage
        self._lifecycle = Condition()
        self._active = 0
        self._closed = False

    @contextmanager
    def _use_client(self) -> Iterator[QdrantClient]:
        # Only construction and shutdown are exclusive. Keep SDK requests concurrent.
        with self._lifecycle:
            if self._closed:
                raise KnowledgeProviderError("QDRANT_UNAVAILABLE", "The vector index is closed.")
            if self._client is None:
                try:
                    # Publish only a fully constructed client. A later call can retry.
                    self._client = QdrantClient(url=self._url, timeout=self._timeout)
                except Exception:
                    raise KnowledgeProviderError(
                        "QDRANT_UNAVAILABLE", "The knowledge vector index is unavailable."
                    ) from None
            client = self._client
            self._active += 1
        try:
            yield client
        finally:
            with self._lifecycle:
                self._active -= 1
                if self._closed and not self._active:
                    self._lifecycle.notify_all()

    def close(self) -> None:
        """Drain active operations and release the client once, without creating it."""

        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            self._lifecycle.wait_for(lambda: not self._active)
            client, self._client = self._client, None
        close = getattr(client, "close", None)
        if close is not None:
            close()

    @staticmethod
    def _expected_vectors(
        size: int,
    ) -> tuple[dict[str, models.VectorParams], dict[str, models.SparseVectorParams]]:
        return (
            {"dense": models.VectorParams(size=size, distance=models.Distance.COSINE)},
            {"sparse": models.SparseVectorParams(modifier=models.Modifier.IDF)},
        )

    @staticmethod
    def _vector_params_match(actual: Any, expected_size: int) -> bool:
        if not isinstance(actual, dict) or set(actual) != {"dense"}:
            return False
        dense = actual["dense"]
        distance = getattr(getattr(dense, "distance", None), "value", dense.distance)
        return dense.size == expected_size and str(distance).lower() == "cosine"

    @staticmethod
    def _sparse_params_match(actual: Any) -> bool:
        if not isinstance(actual, dict) or set(actual) != {"sparse"}:
            return False
        sparse = actual["sparse"]
        if sparse is None:
            return False
        if isinstance(sparse, Mapping):
            if "modifier" not in sparse:
                return True
            modifier = sparse["modifier"]
        else:
            # Qdrant versions before sparse modifier exposure may omit the field.
            if not hasattr(sparse, "modifier"):
                return True
            modifier = sparse.modifier
        value = getattr(modifier, "value", modifier)
        return str(value).lower() == models.Modifier.IDF.value

    def _validate_schema(self, info: Any) -> None:
        params = info.config.params
        if not self._vector_params_match(params.vectors, self.dense_vector_size):
            raise KnowledgeProviderError(
                "QDRANT_SCHEMA_MISMATCH",
                "The Qdrant dense vector schema is incompatible.",
            )
        if not self._sparse_params_match(params.sparse_vectors):
            raise KnowledgeProviderError(
                "QDRANT_SCHEMA_MISMATCH",
                "The Qdrant sparse vector schema is incompatible.",
            )

    def ensure_collection(self) -> None:
        with self._use_client() as client:
            self._ensure_collection(client)

    def _ensure_collection(self, client: QdrantClient) -> None:
        try:
            if not client.collection_exists(self.collection_name):
                vectors, sparse_vectors = self._expected_vectors(self.dense_vector_size)
                try:
                    client.create_collection(
                        collection_name=self.collection_name,
                        vectors_config=vectors,
                        sparse_vectors_config=sparse_vectors,
                    )
                except UnexpectedResponse as exc:
                    # Another worker can win the initial existence check.
                    # Still read and validate the winning schema below.
                    if exc.status_code != 409:
                        raise
            # A competing create may expose the name before shards are readable
            # (404 or Qdrant 1.13's 500 '0 of 0 read operations failed').
            # Retry only the read, never replay a write after an ambiguous error.
            delays = iter((0.05, 0.1, 0.2, 0.4))
            while True:
                try:
                    info = client.get_collection(self.collection_name)
                    break
                except UnexpectedResponse as exc:
                    if exc.status_code not in (404, 500) or (delay := next(delays, None)) is None:
                        raise
                    time.sleep(delay)
            self._validate_schema(info)
            schema = info.payload_schema or {}
            # Check all existing indexes before making any additive changes.
            for field in _KEYWORD_FIELDS:
                if field in schema and schema[field].data_type != models.PayloadSchemaType.KEYWORD:
                    raise KnowledgeProviderError(
                        "QDRANT_SCHEMA_MISMATCH",
                        f"The Qdrant payload index for {field} must be keyword.",
                    )
            for field in _KEYWORD_FIELDS:
                if field not in schema:
                    client.create_payload_index(
                        collection_name=self.collection_name,
                        field_name=field,
                        field_schema=models.PayloadSchemaType.KEYWORD,
                        wait=True,
                    )
        except KnowledgeProviderError:
            raise
        except Exception as exc:
            raise KnowledgeProviderError(
                "QDRANT_UNAVAILABLE",
                "The knowledge vector index is unavailable.",
            ) from exc

    @staticmethod
    def _validate_record(record: VectorRecord, expected_size: int) -> None:
        if len(record.dense) != expected_size or not all(
            math.isfinite(value) for value in record.dense
        ):
            raise KnowledgeProviderError(
                "INVALID_DENSE_VECTOR",
                "The dense vector is invalid.",
            )
        if len(record.sparse.indices) != len(record.sparse.values):
            raise KnowledgeProviderError(
                "INVALID_SPARSE_VECTOR",
                "The sparse vector is invalid.",
            )
        if tuple(sorted(set(record.sparse.indices))) != record.sparse.indices or any(
            index < 0 or not math.isfinite(value) or value < 0
            for index, value in zip(record.sparse.indices, record.sparse.values, strict=True)
        ):
            raise KnowledgeProviderError(
                "INVALID_SPARSE_VECTOR",
                "The sparse vector is invalid.",
            )

    def upsert(self, records: Sequence[VectorRecord]) -> None:
        for record in records:
            self._validate_record(record, self.dense_vector_size)
        points = [
            models.PointStruct(
                id=record.point_id,
                vector={
                    "dense": list(record.dense),
                    "sparse": models.SparseVector(
                        indices=list(record.sparse.indices),
                        values=list(record.sparse.values),
                    ),
                },
                payload=record.payload,
            )
            for record in records
        ]
        if not points:
            return
        try:
            with self._use_client() as client:
                result = client.upsert(self.collection_name, points=points, wait=True)
            if result.status != models.UpdateStatus.COMPLETED:
                # Acceptance alone cannot authorize READY. Reconciliation can
                # safely replay the same deterministic point IDs.
                raise RuntimeError("Unconfirmed vector write")
        except Exception as exc:
            raise KnowledgeProviderError(
                "QDRANT_UNAVAILABLE",
                "The knowledge vector index is unavailable.",
            ) from exc

    def gc_page(self, workspace: UUID, offset: Cursor = None) -> VectorPage:
        fields = (
            "workspace_id",
            "knowledge_base_id",
            "document_id",
            "document_revision_id",
            "chunk_id",
        )
        try:
            with self._use_client() as client:
                self._validate_schema(client.get_collection(self.collection_name))
                rows, cursor = client.scroll(
                    collection_name=self.collection_name,
                    scroll_filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="workspace_id", match=models.MatchValue(value=str(workspace))
                            )
                        ]
                    ),
                    with_payload=list(fields),
                    with_vectors=False,
                    limit=PAGE_SIZE,
                    offset=offset,
                    consistency="all",
                )
        except KnowledgeProviderError:
            raise
        except Exception:
            raise KnowledgeProviderError(
                "QDRANT_UNAVAILABLE", "Vector inspection failed."
            ) from None
        points = []
        for row in rows:
            values = [(row.payload or {}).get(key) for key in fields]
            if all(isinstance(value, str) for value in values):
                point = VectorIdentity(*values, point_id=str(row.id))
                if point.valid_for(workspace):
                    points.append(point)
        return VectorPage(len(rows), tuple(points), cursor)

    def delete_gc_points(self, workspace: UUID, points: tuple[VectorIdentity, ...]) -> None:
        if not 0 < len(points) <= PAGE_SIZE or any(not p.valid_for(workspace) for p in points):
            raise ValueError("Invalid GC selection")
        # Match each ID and its full ownership tuple atomically, never the
        # Cartesian product of several independent MatchAny filters.
        selector = models.Filter(
            should=[
                models.Filter(
                    must=[
                        models.HasIdCondition(has_id=[p.point_id]),
                        *[
                            models.FieldCondition(
                                key=key, match=models.MatchValue(value=getattr(p, key))
                            )
                            for key in (
                                "workspace_id",
                                "knowledge_base_id",
                                "document_id",
                                "document_revision_id",
                                "chunk_id",
                            )
                        ],
                    ]
                )
                for p in points
            ]
        )
        # Construction can fail before dispatch. Only an attempted delete is ambiguous.
        with self._use_client() as client:
            try:
                result = client.delete(
                    collection_name=self.collection_name,
                    points_selector=selector,
                    wait=True,
                    ordering=models.WriteOrdering.STRONG,
                )
                if result.status == models.UpdateStatus.COMPLETED:
                    return
            except Exception:
                pass
        raise KnowledgeProviderError("UNKNOWN_OUTCOME", "Vector GC outcome is unconfirmed.")

    @staticmethod
    def _scope_filter(scope: VectorScope) -> models.Filter:
        must_not = []
        if scope.excluded_chunk_ids:
            must_not.append(
                models.FieldCondition(
                    key="chunk_id",
                    match=models.MatchAny(any=list(scope.excluded_chunk_ids)),
                )
            )
        return models.Filter(
            must=[
                models.FieldCondition(
                    key="workspace_id",
                    match=models.MatchValue(value=scope.workspace_id),
                ),
                models.FieldCondition(
                    key="knowledge_base_id",
                    match=models.MatchValue(value=scope.knowledge_base_id),
                ),
                models.FieldCondition(
                    key="document_revision_id",
                    match=models.MatchAny(any=list(scope.document_revision_ids)),
                ),
            ],
            must_not=must_not,
        )

    def validate_revision_coverage(self, scope: VectorScope) -> None:
        """Refuse a missing or partially reindexed snapshot before paid recall.

        A revision needs at least one point in this profile. Check the scoped
        payload, not collection-wide size, query matches or excluded chunks.
        """
        if not self.require_revision_coverage or not scope.document_revision_ids:
            return
        missing = KnowledgeProviderError(
            "KNOWLEDGE_REINDEX_REQUIRED",
            "The selected retrieval profile requires reindexing this snapshot.",
        )
        try:
            with self._use_client() as client:
                revisions = dict.fromkeys(scope.document_revision_ids)
                for batch in batched(revisions, _REVISION_BATCH_SIZE):
                    target = replace(scope, document_revision_ids=batch, excluded_chunk_ids=())
                    result = client.facet(
                        self.collection_name,
                        key="document_revision_id",
                        facet_filter=self._scope_filter(target),
                        limit=len(batch),
                        exact=True,
                    )
                    if {hit.value for hit in result.hits if hit.count > 0} != set(batch):
                        raise missing
        except KnowledgeProviderError:
            raise
        except UnexpectedResponse as exc:
            if exc.status_code == 404:
                raise missing from None
            raise KnowledgeProviderError("QDRANT_UNAVAILABLE", "Index check failed.") from None
        except Exception:
            raise KnowledgeProviderError("QDRANT_UNAVAILABLE", "Index check failed.") from None

    @staticmethod
    def _hits(response: Any) -> tuple[VectorSearchHit, ...]:
        return tuple(
            VectorSearchHit(
                point_id=str(point.id),
                score=float(point.score),
                payload=dict(point.payload or {}),
            )
            for point in response.points
        )

    def _search(
        self,
        query: list[float] | models.SparseVector,
        using: str,
        scope: VectorScope,
        limit: int,
    ) -> tuple[VectorSearchHit, ...]:
        if limit <= 0:
            return ()
        with self._use_client() as client:
            return self._search_batches(client, query, using, scope, limit)

    def _search_batches(
        self,
        client: QdrantClient,
        query: list[float] | models.SparseVector,
        using: str,
        scope: VectorScope,
        limit: int,
    ) -> tuple[VectorSearchHit, ...]:
        revisions = dict.fromkeys(scope.document_revision_ids)
        excluded = set(scope.excluded_chunk_ids)
        best: dict[str, VectorSearchHit] = {}
        for batch in batched(revisions, _REVISION_BATCH_SIZE):
            # Any one batch may supply the entire global top-k. Scores use the
            # same named vector and collection (including collection-wide IDF).
            with qdrant_span():
                response = client.query_points(
                    self.collection_name,
                    query=query,
                    using=using,
                    query_filter=self._scope_filter(replace(scope, document_revision_ids=batch)),
                    limit=limit,
                    with_payload=True,
                    with_vectors=False,
                )
            allowed = set(batch)
            for hit in self._hits(response):
                payload = hit.payload
                chunk = payload.get("chunk_id")
                if (
                    payload.get("workspace_id") != scope.workspace_id
                    or payload.get("knowledge_base_id") != scope.knowledge_base_id
                    or payload.get("document_revision_id") not in allowed
                    or not isinstance(chunk, str)
                    or not chunk
                    or chunk in excluded
                    or not math.isfinite(hit.score)
                ):
                    continue
                previous = best.get(hit.point_id)
                if previous is None or hit.score > previous.score:
                    best[hit.point_id] = hit
            if len(revisions) > _REVISION_BATCH_SIZE:
                ranked = sorted(best.values(), key=lambda hit: (-hit.score, hit.point_id))
                best = {hit.point_id: hit for hit in ranked[:limit]}
        return tuple(best.values())

    def dense_search(
        self,
        query: Sequence[float],
        *,
        scope: VectorScope,
        limit: int,
    ) -> tuple[VectorSearchHit, ...]:
        if not scope.document_revision_ids:
            return ()
        if len(query) != self.dense_vector_size or not all(math.isfinite(value) for value in query):
            raise KnowledgeProviderError("INVALID_DENSE_VECTOR", "The dense vector is invalid.")
        try:
            return self._search(list(query), "dense", scope, limit)
        except Exception as exc:
            raise KnowledgeProviderError(
                "QDRANT_UNAVAILABLE",
                "The knowledge vector index is unavailable.",
            ) from exc

    def sparse_search(
        self,
        query: SparseEncoding,
        *,
        scope: VectorScope,
        limit: int,
    ) -> tuple[VectorSearchHit, ...]:
        if not scope.document_revision_ids:
            return ()
        if (
            len(query.indices) != len(query.values)
            or tuple(sorted(set(query.indices))) != query.indices
            or any(
                index < 0 or not math.isfinite(value) or value < 0
                for index, value in zip(query.indices, query.values, strict=True)
            )
        ):
            raise KnowledgeProviderError("INVALID_SPARSE_VECTOR", "The sparse vector is invalid.")
        try:
            vector = models.SparseVector(indices=list(query.indices), values=list(query.values))
            return self._search(vector, "sparse", scope, limit)
        except Exception as exc:
            raise KnowledgeProviderError(
                "QDRANT_UNAVAILABLE",
                "The knowledge vector index is unavailable.",
            ) from exc


__all__ = ["QdrantVectorIndex"]
