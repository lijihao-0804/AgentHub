"""Workspace-scoped management of artifacts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from packages.agent_runtime.models import AgentRun
from packages.artifacts.drafting import DraftReport, SourceArtifactRecord, build_report_draft
from packages.artifacts.models import Artifact
from packages.artifacts.renderers import RenderedExport, render_artifact_export
from packages.artifacts.schemas import (
    ANALYSIS_FINDING,
    INCIDENT_REPORT,
    SUPPORT_HANDOFF,
    validate_artifact_content,
)
from packages.artifacts.sources import eligible_run, visible_source
from packages.control_plane.rbac import WORKSPACE_ADMIN, WORKSPACE_READ
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.handoffs.models import HandoffCase
from packages.handoffs.service import access
from packages.threads.coach_models import thread_scope
from packages.threads.models import AgentThread, ThreadTurn

AGENT_RUN = "agent_run"

NOT_FOUND = "ARTIFACT_NOT_FOUND"
NOT_FOUND_MESSAGE = "The artifact was not found."

MAX_TITLE_LENGTH = 300
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(context.workspace_id)
    except (TypeError, ValueError):
        raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None


def _principal_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        if context.user_id is None:
            raise ValueError
        return UUID(context.user_id)
    except (TypeError, ValueError):
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from None


def _require(context: WorkspaceExecutionContext, permission: str) -> UUID:
    if permission not in context.permissions:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    return _workspace_id(context)


def _not_found() -> NoReturn:
    raise AgentHubError(NOT_FOUND, NOT_FOUND_MESSAGE, 404)


def _require_content(context: WorkspaceExecutionContext) -> UUID:
    _require(context, WORKSPACE_READ)
    return _require(context, AGENT_RUN)


# Titles can be excerpts of prompts or SQL, even on copies without a run_id.
_METADATA = (
    Artifact.id,
    Artifact.workspace_id,
    Artifact.thread_id,
    Artifact.run_id,
    Artifact.type,
    Artifact.created_by,
    Artifact.created_at,
    Artifact.updated_at,
)


def _metadata_only(row: Artifact) -> Artifact:
    # Never mutate a tracked row or return a deferred loader to the caller.
    return Artifact(
        **{column.key: getattr(row, column.key) for column in _METADATA},
        title="",
        content={},
    )


def _validated_title(value: str) -> str:
    title = value.strip()
    if not title or len(title) > MAX_TITLE_LENGTH:
        raise AgentHubError("ARTIFACT_INVALID", "The artifact title is invalid.", 422)
    return title


class ArtifactService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def list_for_thread(
        self,
        context: WorkspaceExecutionContext,
        thread_id: UUID,
        *,
        artifact_type: str | None = None,
        limit: int = DEFAULT_PAGE_SIZE,
        offset: int = 0,
    ) -> list[Artifact]:
        workspace_id = _require(context, WORKSPACE_READ)
        bounded = max(1, min(limit, MAX_PAGE_SIZE))
        async with self.session_factory() as session:
            await self._require_thread(session, workspace_id, thread_id)
            query = select(Artifact).where(
                Artifact.workspace_id == workspace_id,
                Artifact.thread_id == thread_id,
                visible_source(),
            )
            if artifact_type is not None:
                query = query.where(Artifact.type == artifact_type)
            query = (
                query.order_by(Artifact.created_at.desc(), Artifact.id.desc())
                .limit(bounded)
                .offset(max(offset, 0))
            )
            if AGENT_RUN not in context.permissions:
                query = query.options(load_only(*_METADATA, raiseload=True))
                return [_metadata_only(row) for row in await session.scalars(query)]
            return list(await session.scalars(query))

    async def get(self, context: WorkspaceExecutionContext, artifact_id: UUID) -> Artifact:
        workspace_id = _require(context, WORKSPACE_READ)
        async with self.session_factory() as session:
            query = select(Artifact).where(
                thread_scope(Artifact.thread_id),
                Artifact.workspace_id == workspace_id,
                Artifact.id == artifact_id,
                visible_source(),
            )
            may_read = AGENT_RUN in context.permissions
            if not may_read:
                query = query.options(load_only(*_METADATA, raiseload=True))
            artifact = await session.scalar(query)
            if artifact is None:
                _not_found()
            return artifact if may_read else _metadata_only(artifact)

    async def export(
        self,
        context: WorkspaceExecutionContext,
        artifact_id: UUID,
        *,
        fmt: str,
    ) -> RenderedExport:
        _require(context, AGENT_RUN)
        artifact = await self.get(context, artifact_id)
        return render_artifact_export(
            artifact.type,
            artifact.title,
            artifact.content,
            fmt=fmt,
            artifact_id=artifact.id,
            created_at=artifact.created_at,
        )

    async def draft_report(
        self,
        context: WorkspaceExecutionContext,
        thread_id: UUID,
        *,
        target_type: str,
    ) -> DraftReport:
        workspace_id = _require_content(context)
        async with self.session_factory() as session:
            thread = await session.scalar(
                select(AgentThread).where(
                    thread_scope(AgentThread.id),
                    AgentThread.workspace_id == workspace_id,
                    AgentThread.id == thread_id,
                )
            )
            if thread is None:
                raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)

            artifacts = list(
                await session.scalars(
                    select(Artifact)
                    .where(
                        Artifact.workspace_id == workspace_id,
                        Artifact.thread_id == thread_id,
                        visible_source(),
                    )
                    .order_by(Artifact.created_at.desc(), Artifact.id.desc())
                    .limit(MAX_PAGE_SIZE)
                )
            )
            turn_scope = (
                ThreadTurn.workspace_id == workspace_id,
                ThreadTurn.thread_id == thread_id,
            )
            turn_inputs: list[str] = []
            if target_type in {ANALYSIS_FINDING, INCIDENT_REPORT, SUPPORT_HANDOFF}:
                order = (
                    ThreadTurn.sequence.desc()
                    if target_type == ANALYSIS_FINDING
                    else ThreadTurn.sequence.asc()
                )
                turn_inputs = list(
                    await session.scalars(
                        select(ThreadTurn.user_input)
                        .where(*turn_scope)
                        .order_by(order)
                        .limit(50 if target_type == SUPPORT_HANDOFF else 1)
                    )
                )
            run_outputs: list[str] = []
            if target_type == SUPPORT_HANDOFF:
                # The first 50 inputs are not a reliable window on the latest response.
                latest = await session.scalar(
                    select(AgentRun.final_output)
                    .join(ThreadTurn, ThreadTurn.agent_run_id == AgentRun.id)
                    .where(
                        *turn_scope,
                        AgentRun.workspace_id == workspace_id,
                        AgentRun.thread_id == thread_id,
                        AgentRun.thread_turn_id == ThreadTurn.id,
                        eligible_run(),
                        AgentRun.final_output.regexp_match(r"\S"),
                    )
                    .order_by(ThreadTurn.sequence.desc())
                    .limit(1)
                )
                if latest and latest.strip():
                    run_outputs.append(latest.strip())

        sources = [
            SourceArtifactRecord(
                id=item.id,
                type=item.type,
                title=item.title,
                content=item.content,
            )
            for item in artifacts
        ]
        return build_report_draft(
            target_type,
            thread_title=thread.title,
            sources=sources,
            turn_inputs=turn_inputs,
            run_outputs=run_outputs,
        )

    async def create(
        self,
        context: WorkspaceExecutionContext,
        thread_id: UUID,
        *,
        artifact_type: str,
        title: str,
        content: Any,
    ) -> Artifact:
        workspace_id = _require(context, AGENT_RUN)
        created_by = _principal_id(context)
        clean_title = _validated_title(title)
        # Validate before touching the thread, so a bad body never costs a
        # lookup, and never lands half-written.
        validated = validate_artifact_content(artifact_type, content)
        async with self.session_factory() as session:
            await self._require_thread(session, workspace_id, thread_id)
            artifact = Artifact(
                workspace_id=workspace_id,
                thread_id=thread_id,
                run_id=None,
                type=artifact_type,
                title=clean_title,
                content=validated,
                created_by=created_by,
            )
            session.add(artifact)
            await session.commit()
            await session.refresh(artifact)
            return artifact

    async def update(
        self,
        context: WorkspaceExecutionContext,
        artifact_id: UUID,
        *,
        title: str | None = None,
        content: Any | None = None,
    ) -> Artifact:
        workspace_id = _require(context, AGENT_RUN)
        async with self.session_factory() as session:
            artifact = await self._load(session, workspace_id, artifact_id)
            await self._retain_handoff_evidence(session, artifact)
            if artifact.run_id is not None:
                # An agent-produced artifact is the record of one execution.
                # Editing it would make it no longer a record. The user saves
                # their own copy instead, which has no run.
                raise AgentHubError(
                    "ARTIFACT_NOT_EDITABLE",
                    "An artifact produced by a run cannot be edited; save a copy instead.",
                    409,
                )
            if title is not None:
                artifact.title = _validated_title(title)
            if content is not None:
                artifact.content = validate_artifact_content(artifact.type, content)
            artifact.updated_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(artifact)
            return artifact

    async def delete(self, context: WorkspaceExecutionContext, artifact_id: UUID) -> None:
        workspace_id = _require(context, AGENT_RUN)
        async with self.session_factory() as session:
            _, actor, permissions = await access(session, context, AGENT_RUN)
            artifact = await self._load(session, workspace_id, artifact_id)
            await self._retain_handoff_evidence(session, artifact)
            if artifact.run_id is not None:
                raise AgentHubError("ARTIFACT_NOT_EDITABLE", "Run evidence cannot be deleted.", 409)
            if actor != artifact.created_by and WORKSPACE_ADMIN not in permissions:
                raise AgentHubError("FORBIDDEN", "Only the creator or an admin may delete.", 403)
            await session.delete(artifact)
            await session.commit()

    async def _load(self, session: AsyncSession, workspace_id: UUID, artifact_id: UUID) -> Artifact:
        artifact = await session.scalar(
            select(Artifact)
            .where(
                thread_scope(Artifact.thread_id),
                Artifact.workspace_id == workspace_id,
                Artifact.id == artifact_id,
            )
            .with_for_update()
        )
        if artifact is None:
            _not_found()
        return artifact

    async def _retain_handoff_evidence(self, session: AsyncSession, artifact: Artifact) -> None:
        existing = await session.scalar(
            select(HandoffCase.id).where(
                HandoffCase.workspace_id == artifact.workspace_id,
                HandoffCase.source_artifact_id == artifact.id,
            )
        )
        if existing is not None:
            raise AgentHubError(
                "HANDOFF_EVIDENCE_RETAINED",
                "The source of a human handoff must be retained unchanged.",
                409,
            )

    async def _require_thread(
        self, session: AsyncSession, workspace_id: UUID, thread_id: UUID
    ) -> None:
        exists = await session.scalar(
            select(AgentThread.id).where(
                thread_scope(AgentThread.id),
                AgentThread.workspace_id == workspace_id,
                AgentThread.id == thread_id,
            )
        )
        if exists is None:
            raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)


__all__ = ["ArtifactService", "NOT_FOUND"]
