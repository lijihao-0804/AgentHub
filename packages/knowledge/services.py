from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable, Awaitable, Callable
from datetime import date
from typing import NoReturn
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.audit import append_audit
from packages.core.config.settings import Settings, get_settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.blob_store import BlobStore, BlobStoreError
from packages.knowledge.chunking_policy import ChunkingPolicy, ChunkingStrategy
from packages.knowledge.models import (
    Document,
    DocumentRevision,
    IngestionJob,
    IngestionJobStatus,
    KnowledgeBase,
    KnowledgeSnapshotItem,
    RevisionIngestionStatus,
)
from packages.knowledge.queue import IngestionQueue
from packages.knowledge.upload_security import UploadSecurityError

logger = logging.getLogger(__name__)


async def release_upload_reads(session: AsyncSession) -> bool:
    """End the request's read-only transaction before waiting for file I/O."""
    in_transaction = getattr(session, "in_transaction", None)
    if in_transaction is None or not in_transaction():
        return False
    if session.new or session.dirty or session.deleted or session.in_nested_transaction():
        raise RuntimeError("Uploads require a clean request session")
    await session.rollback()
    return True


class KnowledgeService:
    async def create_knowledge_base(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        name: str,
        chunking_strategy: ChunkingStrategy = ChunkingStrategy.FIXED,
    ) -> KnowledgeBase:
        self._require_permission(context, "knowledge_create")
        workspace_id = self._workspace_id(context)
        knowledge_base = KnowledgeBase(
            workspace_id=workspace_id, name=name.strip(), chunking_strategy=chunking_strategy
        )
        session.add(knowledge_base)
        await session.flush()
        append_audit(
            session,
            action="knowledge_base_create",
            resource_type="knowledge_base",
            resource_id=str(knowledge_base.id),
            request_id=context.request_id,
            actor_user_id=self._user_id(context),
            organization_id=self._organization_id(context),
            workspace_id=workspace_id,
            safe_metadata={"outcome": "success"},
        )
        await session.commit()
        return knowledge_base

    async def list_knowledge_bases(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
    ) -> list[KnowledgeBase]:
        workspace_id = self._workspace_id(context)
        result = await session.scalars(
            select(KnowledgeBase)
            .where(KnowledgeBase.workspace_id == workspace_id)
            .order_by(KnowledgeBase.created_at, KnowledgeBase.id)
        )
        return list(result)

    async def upload_document(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        filename: str,
        media_type: str,
        chunks: AsyncIterable[bytes],
        document_id: UUID | None = None,
        blob_store: BlobStore,
        queue: IngestionQueue,
        chunking_strategy: ChunkingStrategy | None = None,
        settings: Settings | None = None,
        refresh_access: Callable[[], Awaitable[WorkspaceExecutionContext]] | None = None,
    ) -> tuple[Document, DocumentRevision, IngestionJob]:
        permission = "knowledge_edit" if document_id is not None else "knowledge_create"
        self._require_permission(context, permission)
        workspace_id = self._workspace_id(context)
        base_query = select(KnowledgeBase).where(
            KnowledgeBase.id == knowledge_base_id,
            KnowledgeBase.workspace_id == workspace_id,
        )
        document_query = select(Document).where(
            Document.id == document_id,
            Document.workspace_id == workspace_id,
            Document.knowledge_base_id == knowledge_base_id,
        )
        if await session.scalar(base_query) is None:
            self._not_found()
        if document_id is not None and await session.scalar(document_query) is None:
            self._not_found()
        ended_read = await release_upload_reads(session)
        blob_key = uuid4().hex
        try:
            stored_blob = await blob_store.put(blob_key, chunks)
        except UploadSecurityError as exc:
            raise AgentHubError(exc.code, exc.message, 422) from None
        except BlobStoreError:
            raise AgentHubError(
                "BLOB_WRITE_FAILED", "The uploaded file could not be stored.", 503
            ) from None

        try:
            if ended_read and refresh_access is not None:
                fresh = await refresh_access()
                if (
                    fresh.user_id != context.user_id
                    or fresh.workspace_id != context.workspace_id
                    or fresh.organization.organization_id != context.organization.organization_id
                ):
                    self._not_found()
                self._require_permission(fresh, permission)
            knowledge_base = await session.scalar(
                base_query.with_for_update(read=True).execution_options(populate_existing=True)
            )
            if knowledge_base is None:
                self._not_found()
            strategy = (
                chunking_strategy or knowledge_base.chunking_strategy or ChunkingStrategy.FIXED
            )
            policy = ChunkingPolicy.resolve(
                ChunkingStrategy(strategy), media_type, settings or get_settings()
            )
            if document_id is None:
                document = Document(
                    workspace_id=workspace_id,
                    knowledge_base_id=knowledge_base_id,
                    name=filename,
                )
                session.add(document)
                await session.flush()
            else:
                # Take the per-document allocation lock after streaming the blob.
                # The next SELECT then sees the previous uploader's committed number.
                document = await session.scalar(
                    document_query.with_for_update(key_share=True).execution_options(
                        populate_existing=True
                    )
                )
                if document is None:
                    self._not_found()

            latest_revision = await session.scalar(
                select(DocumentRevision.revision_number)
                .where(DocumentRevision.document_id == document.id)
                .order_by(DocumentRevision.revision_number.desc())
                .limit(1)
            )
            revision = DocumentRevision(
                workspace_id=workspace_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document.id,
                revision_number=(latest_revision or 0) + 1,
                original_filename=filename,
                blob_key=stored_blob.blob_key,
                media_type=media_type,
                file_size=stored_blob.size_bytes,
                chunking_strategy=policy.strategy,
                chunk_size_chars=policy.size_chars,
                chunk_overlap_chars=policy.overlap_chars,
            )
            session.add(revision)
            await session.flush()
            job = IngestionJob(
                workspace_id=workspace_id,
                knowledge_base_id=knowledge_base_id,
                document_revision_id=revision.id,
            )
            session.add(job)
            # The durable-identity confirmation below must name this exact row.
            # A mapped UUID default is otherwise not materialized until COMMIT,
            # which is too late if the acknowledgement is lost.
            await session.flush()
            append_audit(
                session,
                action="document_revision_upload",
                resource_type="document_revision",
                resource_id=str(revision.id),
                request_id=context.request_id,
                actor_user_id=self._user_id(context),
                organization_id=self._organization_id(context),
                workspace_id=workspace_id,
                safe_metadata={
                    "knowledge_base_id": str(knowledge_base_id),
                    "document_id": str(document.id),
                    "revision_number": revision.revision_number,
                    "file_size": stored_blob.size_bytes,
                },
            )
        except (Exception, asyncio.CancelledError) as exc:
            # No COMMIT was attempted yet, so there is no durable row that can
            # refer to these bytes.
            try:
                await session.rollback()
            finally:
                await blob_store.delete(stored_blob.blob_key)
            if isinstance(exc, IntegrityError):
                raise AgentHubError(
                    "DOCUMENT_UPLOAD_FAILED", "The document could not be recorded.", 409
                ) from exc
            raise

        document_id = document.id
        revision_id = revision.id
        job_id = job.id
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            durable = await self._confirm_durable_upload(
                session,
                workspace_id=workspace_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                revision_id=revision_id,
                job_id=job_id,
            )
            if durable is None:
                # IntegrityError is raised by the server while applying the
                # transaction, so this transaction definitely did not commit.
                await release_upload_reads(session)
                await blob_store.delete(stored_blob.blob_key)
                raise AgentHubError(
                    "DOCUMENT_UPLOAD_FAILED", "The document could not be recorded.", 409
                ) from exc
            document, revision, job = durable
        except Exception:
            # A commit acknowledgement can be lost after the server committed.
            # Rollback only describes the client session; it cannot prove the
            # revision is absent. Confirm by the UUID established before COMMIT
            # and otherwise preserve the only copy of the source bytes.
            try:
                await session.rollback()
            except Exception:
                pass
            durable = await self._confirm_durable_upload(
                session,
                workspace_id=workspace_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                revision_id=revision_id,
                job_id=job_id,
            )
            if durable is None:
                raise
            document, revision, job = durable
        # Confirmation after a lost acknowledgement may have opened another
        # read transaction. Detach the response rows before ending it.
        if getattr(session, "in_transaction", lambda: False)():
            for row in (document, revision, job):
                session.expunge(row)
            await release_upload_reads(session)
        try:
            await queue.enqueue(job_id)
        except Exception:
            logger.warning(
                "knowledge_ingestion_enqueue_failed",
                extra={"job_id": str(job_id), "adapter": type(queue).__name__},
            )
        return document, revision, job

    @staticmethod
    async def _confirm_durable_upload(
        session: AsyncSession,
        *,
        workspace_id: UUID,
        knowledge_base_id: UUID,
        document_id: UUID,
        revision_id: UUID,
        job_id: UUID,
    ) -> tuple[Document, DocumentRevision, IngestionJob] | None:
        """Look up the exact rows established before COMMIT.

        The UUIDs are assigned before the commit attempt and therefore survive a
        lost acknowledgement. Any incomplete or failed lookup leaves the blob
        retained; absence of a confirmed row is not evidence that deleting the
        only durable source copy is safe.
        """

        try:
            document = await session.scalar(
                select(Document).where(
                    Document.id == document_id,
                    Document.workspace_id == workspace_id,
                    Document.knowledge_base_id == knowledge_base_id,
                )
            )
            revision = await session.scalar(
                select(DocumentRevision).where(
                    DocumentRevision.id == revision_id,
                    DocumentRevision.document_id == document_id,
                    DocumentRevision.workspace_id == workspace_id,
                    DocumentRevision.knowledge_base_id == knowledge_base_id,
                )
            )
            job = await session.scalar(
                select(IngestionJob).where(
                    IngestionJob.id == job_id,
                    IngestionJob.document_revision_id == revision_id,
                    IngestionJob.workspace_id == workspace_id,
                    IngestionJob.knowledge_base_id == knowledge_base_id,
                )
            )
        except Exception:
            return None
        if document is None or revision is None or job is None:
            return None
        return document, revision, job

    async def retry_document_ingestion(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        document_id: UUID,
        queue: IngestionQueue,
    ) -> tuple[Document, DocumentRevision, IngestionJob]:
        """Requeue the latest revision's failed ingestion, in place.

        A revision owns exactly one ingestion job (``uq_ingestion_jobs_revision``),
        so a retry is a reset of that job to PENDING -- attempt count, lease and
        backoff cleared -- never a second job. Without this the failure was terminal:
        the only remedy was re-uploading the file blind.
        """

        self._require_permission(context, "knowledge_edit")
        workspace_id = self._workspace_id(context)
        # Serialize with revision allocation and finalization. Read the latest
        # revision in a separate statement *after* waiting for the document.
        document = await session.scalar(
            select(Document)
            .where(
                Document.workspace_id == workspace_id,
                Document.knowledge_base_id == knowledge_base_id,
                Document.id == document_id,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if document is None:
            self._not_found()
        revision = await session.scalar(
            select(DocumentRevision)
            .where(
                DocumentRevision.workspace_id == workspace_id,
                DocumentRevision.knowledge_base_id == knowledge_base_id,
                DocumentRevision.document_id == document_id,
            )
            .order_by(DocumentRevision.revision_number.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if revision is None:
            self._not_found()
        # Like claim/failure, lock the job before writing the revision. A
        # losing retry must never flush stale FAILED objects over a new owner.
        job = await session.scalar(
            select(IngestionJob)
            .where(
                IngestionJob.workspace_id == workspace_id,
                IngestionJob.knowledge_base_id == knowledge_base_id,
                IngestionJob.document_revision_id == revision.id,
                IngestionJob.status == IngestionJobStatus.FAILED,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            revision.ingestion_status != RevisionIngestionStatus.FAILED
            or job is None
            or job.status != IngestionJobStatus.FAILED
        ):
            raise AgentHubError(
                "KNOWLEDGE_INGESTION_NOT_FAILED",
                "Only a failed ingestion can be retried.",
                409,
            )
        job.status = IngestionJobStatus.PENDING
        job.attempt_count = 0
        job.lease_token = None
        job.lease_expires_at = None
        job.next_attempt_at = None
        job.last_error_code = None
        job.safe_error_message = None
        revision.ingestion_status = RevisionIngestionStatus.PENDING
        await session.commit()
        try:
            await queue.enqueue(job.id)
        except Exception:
            logger.warning(
                "knowledge_ingestion_enqueue_failed",
                extra={"job_id": str(job.id), "adapter": type(queue).__name__},
            )
        return document, revision, job

    async def update_document_lifecycle(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        document_id: UUID,
        effective_date: date | None,
        superseded_by_document_id: UUID | None,
        set_effective_date: bool,
        set_superseded_by: bool,
    ) -> Document:
        """Record which document replaced this one, and when it took effect.

        Reuses ``knowledge_edit``: this is editing a document's metadata, which
        that permission already covers. A lifecycle-specific permission would
        have to be granted to every role that can already replace the file's
        contents, which is strictly more dangerous.

        The two ``set_*`` flags exist because ``None`` is a meaningful value
        here -- "clear the supersession" is a different request from "leave it
        alone", and a plain optional field cannot tell them apart.
        """

        self._require_permission(context, "knowledge_edit")
        workspace_id = self._workspace_id(context)
        # Every lifecycle update in this knowledge base takes this same row
        # lock before reading the replacement graph. Concurrent opposite edges
        # therefore observe one serial order instead of each checking a stale
        # view and both committing.
        locked_knowledge_base = await session.scalar(
            select(KnowledgeBase.id)
            .where(
                KnowledgeBase.id == knowledge_base_id,
                KnowledgeBase.workspace_id == workspace_id,
            )
            .with_for_update()
        )
        if locked_knowledge_base is None:
            self._not_found()
        # Snapshot hashes bind revision membership, not mutable Document fields.
        # Until there are versioned lifecycle fields, permit only a no-op on a
        # pinned document. Snapshot item inserts need an FK key-share lock.
        pinned = (
            select(KnowledgeSnapshotItem.snapshot_id)
            .where(
                KnowledgeSnapshotItem.workspace_id == workspace_id,
                KnowledgeSnapshotItem.knowledge_base_id == knowledge_base_id,
                KnowledgeSnapshotItem.document_id == document_id,
            )
            .exists()
        )
        unchanged = and_(
            Document.effective_date.is_not_distinct_from(effective_date)
            if set_effective_date
            else True,
            Document.superseded_by_document_id.is_not_distinct_from(superseded_by_document_id)
            if set_superseded_by
            else True,
        )
        document = await session.scalar(
            select(Document)
            .where(
                Document.id == document_id,
                Document.workspace_id == workspace_id,
                Document.knowledge_base_id == knowledge_base_id,
                or_(~pinned, unchanged),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if document is None:
            if await session.scalar(select(pinned)):
                raise AgentHubError(
                    "DOCUMENT_LIFECYCLE_FROZEN",
                    "A snapshot references this document. Its lifecycle is frozen.",
                    409,
                )
            self._not_found()
        if set_superseded_by and superseded_by_document_id is not None:
            if superseded_by_document_id == document_id:
                raise AgentHubError(
                    "INVALID_DOCUMENT_SUPERSESSION",
                    "A document cannot supersede itself.",
                    422,
                )
            graph = await session.execute(
                select(Document.id, Document.superseded_by_document_id)
                .where(
                    Document.workspace_id == workspace_id,
                    Document.knowledge_base_id == knowledge_base_id,
                )
                .with_for_update()
            )
            replacements = {row.id: row.superseded_by_document_id for row in graph}
            if superseded_by_document_id not in replacements:
                self._not_found()
            current = superseded_by_document_id
            visited: set[UUID] = set()
            while current is not None:
                if current == document_id or current in visited:
                    raise AgentHubError(
                        "INVALID_DOCUMENT_SUPERSESSION",
                        "The document replacement chain contains a cycle.",
                        422,
                    )
                visited.add(current)
                if current not in replacements:
                    # A direct database write could have produced a cross-scope
                    # edge; it cannot be reasoned about safely.
                    raise AgentHubError(
                        "INVALID_DOCUMENT_SUPERSESSION",
                        "The document replacement chain is invalid.",
                        422,
                    )
                current = replacements[current]
        if set_effective_date:
            document.effective_date = effective_date
        if set_superseded_by:
            document.superseded_by_document_id = superseded_by_document_id
        append_audit(
            session,
            action="document_lifecycle_update",
            resource_type="document",
            resource_id=str(document.id),
            request_id=context.request_id,
            actor_user_id=self._user_id(context),
            organization_id=self._organization_id(context),
            workspace_id=workspace_id,
            safe_metadata={
                "knowledge_base_id": str(knowledge_base_id),
                "effective_date": (
                    document.effective_date.isoformat()
                    if document.effective_date is not None
                    else None
                ),
                "superseded_by_document_id": (
                    str(document.superseded_by_document_id)
                    if document.superseded_by_document_id is not None
                    else None
                ),
            },
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "DOCUMENT_LIFECYCLE_UPDATE_FAILED",
                "The document lifecycle could not be recorded.",
                409,
            ) from exc
        await session.refresh(document)
        return document

    async def list_revisions(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        document_id: UUID,
    ) -> list[tuple[DocumentRevision, IngestionJob]]:
        workspace_id = self._workspace_id(context)
        result = await session.execute(
            select(DocumentRevision, IngestionJob)
            .join(
                IngestionJob,
                (IngestionJob.workspace_id == DocumentRevision.workspace_id)
                & (IngestionJob.document_revision_id == DocumentRevision.id),
            )
            .where(
                DocumentRevision.workspace_id == workspace_id,
                DocumentRevision.knowledge_base_id == knowledge_base_id,
                DocumentRevision.document_id == document_id,
            )
            .order_by(DocumentRevision.revision_number.desc())
        )
        return list(result.all())

    @staticmethod
    def _require_permission(context: WorkspaceExecutionContext, permission: str) -> None:
        if permission not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            return UUID(context.workspace_id)
        except ValueError:
            raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None

    @staticmethod
    def _organization_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            return UUID(context.organization.organization_id)
        except ValueError:
            raise AgentHubError(
                "INVALID_ORGANIZATION", "Organization context is invalid.", 500
            ) from None

    @staticmethod
    def _user_id(context: WorkspaceExecutionContext) -> UUID | None:
        return UUID(context.user_id) if context.user_id is not None else None

    @staticmethod
    def _not_found() -> NoReturn:
        raise AgentHubError("RESOURCE_NOT_FOUND", "Resource was not found.", 404)
