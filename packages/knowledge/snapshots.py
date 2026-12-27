"""Snapshot materialization and runtime resolution for the Knowledge Hub."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.models import (
    Document,
    DocumentChunk,
    DocumentRevision,
    KnowledgeBase,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
    RevisionIngestionStatus,
    RevisionLifecycleStatus,
)
from packages.wiki.models import WikiSourceRevocation

KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION = 1
LATEST_SELECTOR = "LATEST"


def readable_snapshot_revision(source):
    """Filter access after membership verification, without rewriting a frozen pin."""
    return (
        exists()
        .where(
            DocumentRevision.workspace_id == source.workspace_id,
            DocumentRevision.knowledge_base_id == source.knowledge_base_id,
            DocumentRevision.document_id == source.document_id,
            DocumentRevision.id == source.document_revision_id,
            DocumentRevision.ingestion_status == RevisionIngestionStatus.READY,
            DocumentRevision.lifecycle_status.in_(
                (RevisionLifecycleStatus.ACTIVE, RevisionLifecycleStatus.RETIRED)
            ),
            ~exists().where(
                WikiSourceRevocation.workspace_id == DocumentRevision.workspace_id,
                WikiSourceRevocation.knowledge_base_id == DocumentRevision.knowledge_base_id,
                WikiSourceRevocation.document_revision_id == DocumentRevision.id,
            ),
        )
        .correlate(source)
    )


@dataclass(frozen=True, slots=True)
class ResolvedKnowledgeSnapshot:
    """Provider-neutral snapshot identity for runtime consumers."""

    snapshot_id: UUID
    workspace_id: UUID
    knowledge_base_id: UUID
    content_hash: str
    snapshot_schema_version: int
    item_count: int
    created_at: datetime


def _canonical_membership(
    knowledge_base_id: UUID,
    revisions: list[tuple[UUID, UUID]],
    *,
    schema_version: int = KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION,
) -> dict[str, object]:
    return {
        "snapshot_schema_version": schema_version,
        "knowledge_base_id": str(knowledge_base_id),
        "items": [
            {
                "document_id": str(document_id),
                "document_revision_id": str(revision_id),
            }
            for document_id, revision_id in revisions
        ],
    }


def _content_hash(
    knowledge_base_id: UUID,
    revisions: list[tuple[UUID, UUID]],
    *,
    schema_version: int = KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION,
) -> str:
    return canonical_json_hash(
        _canonical_membership(knowledge_base_id, revisions, schema_version=schema_version)
    )


class KnowledgeSnapshotService:
    async def preview_chunks(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        snapshot_id: UUID,
        *,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, object]:
        if not 1 <= limit <= 20 or offset < 0:
            raise AgentHubError("INVALID_PAGINATION", "Invalid preview pagination.", 400)
        snapshot = await self.resolve_snapshot(session, context, knowledge_base_id, snapshot_id)
        query = (
            select(DocumentChunk)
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
                KnowledgeSnapshotItem.workspace_id == snapshot.workspace_id,
                KnowledgeSnapshotItem.knowledge_base_id == knowledge_base_id,
                KnowledgeSnapshotItem.snapshot_id == snapshot_id,
                readable_snapshot_revision(DocumentChunk),
            )
        )
        total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = (
            await session.scalars(
                query.order_by(
                    DocumentChunk.document_revision_id,
                    DocumentChunk.ordinal,
                    DocumentChunk.id,
                )
                .offset(offset)
                .limit(limit)
            )
        ).all()
        return {
            "workspace_id": snapshot.workspace_id,
            "knowledge_base_id": knowledge_base_id,
            "snapshot_id": snapshot_id,
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": [
                {
                    "chunk_id": row.chunk_id,
                    "document_revision_id": row.document_revision_id,
                    "ordinal": row.ordinal,
                    "text": row.text[:4096],
                    "locator": row.locator,
                    "truncated": len(row.text) > 4096,
                }
                for row in rows
            ],
        }

    async def create_current_snapshot(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        *,
        exclude_superseded: bool = False,
    ) -> ResolvedKnowledgeSnapshot:
        """Flush a complete snapshot. The caller owns commit and rollback."""
        self._require_permission(context)
        workspace_id = self._workspace_id(context)
        await self._require_knowledge_base(session, workspace_id, knowledge_base_id)
        revisions = await self._current_revisions(
            session, workspace_id, knowledge_base_id, exclude_superseded=exclude_superseded
        )
        membership = [(revision.document_id, revision.id) for revision in revisions]
        content_hash = _content_hash(knowledge_base_id, membership)

        lookup = select(KnowledgeSnapshot).where(
            KnowledgeSnapshot.workspace_id == workspace_id,
            KnowledgeSnapshot.knowledge_base_id == knowledge_base_id,
            KnowledgeSnapshot.content_hash == content_hash,
        )
        existing = await session.scalar(lookup)
        if existing is not None:
            return await self._resolved(session, existing, expected_membership=membership)

        snapshot = KnowledgeSnapshot(
            workspace_id=workspace_id,
            knowledge_base_id=knowledge_base_id,
            content_hash=content_hash,
            snapshot_schema_version=KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION,
        )
        # begin_nested flushes pending caller work before opening the savepoint.
        # Keep that flush outside the duplicate-insert handler.
        await session.flush()
        try:
            async with session.begin_nested():
                session.add(snapshot)
                await session.flush()
                session.add_all(
                    [
                        KnowledgeSnapshotItem(
                            workspace_id=workspace_id,
                            snapshot_id=snapshot.id,
                            knowledge_base_id=knowledge_base_id,
                            document_id=document_id,
                            document_revision_id=revision_id,
                        )
                        for document_id, revision_id in membership
                    ]
                )
                await session.flush()
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            existing = await session.scalar(lookup)
            if existing is None:
                raise AgentHubError(
                    "SNAPSHOT_MATERIALIZATION_FAILED",
                    "The knowledge snapshot could not be materialized.",
                    409,
                ) from exc
            return await self._resolved(session, existing, expected_membership=membership)

        return await self._resolved(session, snapshot, expected_membership=membership)

    async def resolve_legacy_pins(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        pins: list[tuple[UUID | None, str | None]],
    ) -> list[ResolvedKnowledgeSnapshot]:
        """Recover v1 ownership from exact pins, never from current revisions."""
        resolved = []
        seen: set[UUID] = set()
        for snapshot_id, digest in pins:
            row = await session.scalar(
                select(KnowledgeSnapshot)
                .where(
                    KnowledgeSnapshot.workspace_id == workspace_id,
                    KnowledgeSnapshot.id == snapshot_id,
                    KnowledgeSnapshot.content_hash == digest,
                )
                .execution_options(populate_existing=True)
            )
            if (
                row is None
                or row.workspace_id != workspace_id
                or row.id != snapshot_id
                or row.content_hash != digest
                or row.knowledge_base_id in seen
            ):
                raise AgentHubError(
                    "KNOWLEDGE_SNAPSHOT_INCONSISTENT", "Invalid pinned snapshot.", 409
                )
            seen.add(row.knowledge_base_id)
            resolved.append(await self._resolved(session, row))
        return resolved

    async def resolve_snapshot(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        selector: UUID | str,
    ) -> ResolvedKnowledgeSnapshot:
        self._require_permission(context)
        if isinstance(selector, str) and selector.upper() == LATEST_SELECTOR:
            return await self.create_current_snapshot(session, context, knowledge_base_id)
        try:
            snapshot_id = selector if isinstance(selector, UUID) else UUID(str(selector))
        except (AttributeError, ValueError):
            raise AgentHubError(
                "INVALID_SNAPSHOT_SELECTOR",
                "The knowledge snapshot selector is invalid.",
                400,
            ) from None

        workspace_id = self._workspace_id(context)
        snapshot = await session.scalar(
            select(KnowledgeSnapshot).where(
                KnowledgeSnapshot.id == snapshot_id,
                KnowledgeSnapshot.workspace_id == workspace_id,
                KnowledgeSnapshot.knowledge_base_id == knowledge_base_id,
            )
        )
        if snapshot is None:
            raise AgentHubError("SNAPSHOT_NOT_FOUND", "The knowledge snapshot was not found.", 404)
        return await self._resolved(session, snapshot)

    async def _current_revisions(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        knowledge_base_id: UUID,
        *,
        exclude_superseded: bool = False,
    ) -> list[DocumentRevision]:
        statement = select(DocumentRevision).where(
            DocumentRevision.workspace_id == workspace_id,
            DocumentRevision.knowledge_base_id == knowledge_base_id,
            DocumentRevision.ingestion_status == RevisionIngestionStatus.READY,
            DocumentRevision.lifecycle_status == RevisionLifecycleStatus.ACTIVE,
        )
        # Wiki publication requires current documents. General retrieval has a
        # separate supersession ranking policy and keeps its existing scope.
        if exclude_superseded:
            statement = statement.where(
                exists().where(
                    Document.workspace_id == workspace_id,
                    Document.knowledge_base_id == knowledge_base_id,
                    Document.id == DocumentRevision.document_id,
                    Document.superseded_by_document_id.is_(None),
                )
            )
        result = await session.scalars(
            statement.order_by(
                DocumentRevision.document_id,
                DocumentRevision.revision_number,
                DocumentRevision.id,
            )
        )
        revisions = list(result)
        seen_documents: set[UUID] = set()
        for revision in revisions:
            if revision.document_id in seen_documents:
                raise AgentHubError(
                    "KNOWLEDGE_REVISION_STATE_CONFLICT",
                    "The knowledge base has conflicting current revisions.",
                    409,
                )
            seen_documents.add(revision.document_id)
        return revisions

    async def _resolved(
        self,
        session: AsyncSession,
        snapshot: KnowledgeSnapshot,
        *,
        expected_membership: list[tuple[UUID, UUID]] | None = None,
    ) -> ResolvedKnowledgeSnapshot:
        result = await session.execute(
            select(KnowledgeSnapshotItem.document_id, KnowledgeSnapshotItem.document_revision_id)
            .where(
                KnowledgeSnapshotItem.workspace_id == snapshot.workspace_id,
                KnowledgeSnapshotItem.knowledge_base_id == snapshot.knowledge_base_id,
                KnowledgeSnapshotItem.snapshot_id == snapshot.id,
            )
            .order_by(
                KnowledgeSnapshotItem.document_id,
                KnowledgeSnapshotItem.document_revision_id,
            )
        )
        membership = [(document_id, revision_id) for document_id, revision_id in result]
        if expected_membership is not None and membership != expected_membership:
            raise AgentHubError(
                "KNOWLEDGE_SNAPSHOT_INCONSISTENT",
                "The knowledge snapshot membership is inconsistent.",
                500,
            )
        if (
            _content_hash(
                snapshot.knowledge_base_id,
                membership,
                schema_version=snapshot.snapshot_schema_version,
            )
            != snapshot.content_hash
        ):
            raise AgentHubError(
                "KNOWLEDGE_SNAPSHOT_INCONSISTENT",
                "The knowledge snapshot content hash is inconsistent.",
                500,
            )
        return ResolvedKnowledgeSnapshot(
            snapshot_id=snapshot.id,
            workspace_id=snapshot.workspace_id,
            knowledge_base_id=snapshot.knowledge_base_id,
            content_hash=snapshot.content_hash,
            snapshot_schema_version=snapshot.snapshot_schema_version,
            item_count=len(membership),
            created_at=snapshot.created_at,
        )

    @staticmethod
    async def _require_knowledge_base(
        session: AsyncSession,
        workspace_id: UUID,
        knowledge_base_id: UUID,
    ) -> None:
        exists = await session.scalar(
            select(KnowledgeBase.id).where(
                KnowledgeBase.id == knowledge_base_id,
                KnowledgeBase.workspace_id == workspace_id,
            )
        )
        if exists is None:
            raise AgentHubError(
                "KNOWLEDGE_BASE_NOT_FOUND",
                "The knowledge base was not found.",
                404,
            )

    @staticmethod
    def _require_permission(context: WorkspaceExecutionContext) -> None:
        if "knowledge_run" not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            return UUID(context.workspace_id)
        except ValueError:
            raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None


__all__ = [
    "KNOWLEDGE_SNAPSHOT_SCHEMA_VERSION",
    "LATEST_SELECTOR",
    "KnowledgeSnapshotService",
    "ResolvedKnowledgeSnapshot",
    "readable_snapshot_revision",
]
