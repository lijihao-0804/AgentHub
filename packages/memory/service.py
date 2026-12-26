"""Reading and overriding what an agent remembers, from the outside.

The store in ``packages.memory.store`` owns its own sessions because the
runtime calls it from places where no request session exists. This service is
the request-shaped half: one open session, permission checks, and the workspace
isolation rule that a memory belonging to another workspace is reported as
absent rather than as forbidden.

Reading shared agent memory requires the existing ``agent_run`` or
``agent_edit`` permission. ``workspace_read`` alone is intentionally not
enough because memory content is operational context, not general workspace
metadata. Users can invalidate or reactivate their own private entries. Shared
entries are read-only on this surface.

Nothing here deletes. ``invalidate`` is how a human says "stop using this", and
the row stays so that a run which already used it still explains itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import Agent
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.memory.admission import contains_secret
from packages.memory.contracts import MAX_MEMORY_LENGTH, MIN_MEMORY_LENGTH
from packages.memory.models import MEMORY_KINDS, MEMORY_STATUSES, WorkspaceMemory
from packages.memory.store import (
    _CONFLICT_CHECK_KINDS,
    ACTIVE,
    INVALIDATED,
    MAX_ACTIVE_MEMORIES_PER_OWNER,
    SUPERSEDED,
    SqlAlchemyMemoryStore,
    _detect_conflicting_ids,
    _lock_partition,
    content_hash,
    safe_memory_view,
)

MAX_PAGE_SIZE = 100
# Long enough for a phrase, short enough that nobody pushes a novel through
# LIKE. Memory content itself is capped at 400 characters.
MAX_SEARCH_LENGTH = 200


def _like_pattern(search: str | None) -> str | None:
    """Turn a user's phrase into a LIKE pattern that means what they typed.

    ``%`` and ``_`` are ordinary characters in a memory, so they are escaped
    rather than honoured: a search for "50%" must not match everything. The
    backslash used to escape them has to be escaped first, or the escape
    character itself becomes unsearchable.
    """

    if search is None:
        return None
    text = search.strip()[:MAX_SEARCH_LENGTH]
    if not text:
        return None
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@dataclass(frozen=True, slots=True)
class MemoryPage:
    items: tuple[WorkspaceMemory, ...]
    total: int


class MemoryAdminService:
    async def list_for_agent(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        agent_id: UUID,
        scope: str = "private",
        status: str | None = None,
        kind: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> MemoryPage:
        self._require_any_permission(context, "agent_run", "agent_edit")
        workspace_id = UUID(context.workspace_id)
        await self._require_agent(session, workspace_id=workspace_id, agent_id=agent_id)
        if status is not None and status not in MEMORY_STATUSES:
            raise AgentHubError("VALIDATION_ERROR", "The memory status is invalid.", 422)
        if kind is not None and kind not in MEMORY_KINDS:
            raise AgentHubError("VALIDATION_ERROR", "The memory kind is invalid.", 422)
        limit = max(1, min(limit, MAX_PAGE_SIZE))
        offset = max(0, offset)

        owner_user_id = self._require_user_id(context)
        own = WorkspaceMemory.owner_user_id == owner_user_id
        shared = WorkspaceMemory.owner_user_id.is_(None)
        partitions = {"private": own, "shared": shared, "all": or_(own, shared)}
        if scope not in partitions:
            raise AgentHubError("VALIDATION_ERROR", "Invalid memory scope.", 422)
        conditions = [
            WorkspaceMemory.workspace_id == workspace_id,
            WorkspaceMemory.agent_id == agent_id,
            partitions[scope],
        ]
        if status is not None:
            conditions.append(WorkspaceMemory.status == status)
        if kind is not None:
            conditions.append(WorkspaceMemory.kind == kind)
        pattern = _like_pattern(search)
        if pattern is not None:
            # Substring, not the term overlap the runtime selects with. Someone
            # hunting for the memory that made an answer wrong types a fragment
            # of the sentence they saw, and expects that fragment to match.
            conditions.append(WorkspaceMemory.content.ilike(pattern, escape="\\"))
        total = int(
            await session.scalar(
                select(func.count()).select_from(WorkspaceMemory).where(*conditions)
            )
            or 0
        )
        rows = (
            await session.scalars(
                select(WorkspaceMemory)
                .where(*conditions)
                # ACTIVE sorts before INVALIDATED before SUPERSEDED
                # alphabetically, which happens to be the order a human wants:
                # what it believes now, then what was overridden, then history.
                .order_by(
                    WorkspaceMemory.status,
                    WorkspaceMemory.salience.desc(),
                    WorkspaceMemory.created_at.desc(),
                )
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return MemoryPage(items=tuple(safe_memory_view(row) for row in rows), total=total)

    async def create(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        agent_id: UUID,
        content: str,
        kind: str = "FACT",
        expires_at: datetime | None = None,
        condition: str | None = None,
        scope_tags: list[str] | None = None,
        supersedes_memory_id: UUID | None = None,
    ) -> WorkspaceMemory:
        """Create a strictly user-owned memory for (workspace, agent, user)."""
        self._require_any_permission(context, "agent_run", "agent_edit")
        workspace_id = UUID(context.workspace_id)
        owner_user_id = self._require_user_id(context)
        await self._require_agent(session, workspace_id=workspace_id, agent_id=agent_id)

        normalized_content = " ".join((content or "").split())
        if not MIN_MEMORY_LENGTH <= len(normalized_content) <= MAX_MEMORY_LENGTH:
            raise AgentHubError(
                "VALIDATION_ERROR",
                f"Memory content must be between {MIN_MEMORY_LENGTH} and "
                f"{MAX_MEMORY_LENGTH} characters.",
                422,
            )
        if contains_secret(normalized_content):
            raise AgentHubError(
                "MEMORY_SECRET_REJECTED",
                "Memory content must not contain credentials, tokens, or secrets.",
                422,
            )
        normalized_kind = (kind or "FACT").strip().upper()
        if normalized_kind not in MEMORY_KINDS:
            raise AgentHubError("VALIDATION_ERROR", "The memory kind is invalid.", 422)
        now = datetime.now(UTC)
        if expires_at is not None:
            aware_expires = (
                expires_at.replace(tzinfo=UTC) if expires_at.tzinfo is None else expires_at
            )
            if aware_expires <= now:
                raise AgentHubError(
                    "VALIDATION_ERROR",
                    "Memory expiration time must be in the future.",
                    422,
                )
            expires_at = aware_expires

        if condition is not None:
            condition = " ".join(condition.split())
            if not condition or len(condition) > 200:
                raise AgentHubError("VALIDATION_ERROR", "Invalid memory condition.", 422)
        tags = [tag.strip().lower() for tag in scope_tags or ()]
        if len(tags) > 16 or any(not tag or len(tag) > 64 or not tag.isprintable() for tag in tags):
            raise AgentHubError("VALIDATION_ERROR", "Invalid memory scope tags.", 422)
        if any(contains_secret(value) for value in [condition or "", *(scope_tags or ()), *tags]):
            raise AgentHubError("MEMORY_SECRET_REJECTED", "Unsafe memory metadata.", 422)
        scope_tags = sorted(set(tags)) or None
        digest = content_hash(normalized_content)
        await _lock_partition(session, workspace_id, agent_id, owner_user_id)
        explicit_target: WorkspaceMemory | None = None
        if supersedes_memory_id is not None:
            explicit_target = await self._require_memory(
                session, context, agent_id=agent_id, memory_id=supersedes_memory_id
            )
            if explicit_target.condition != condition or explicit_target.scope_tags != scope_tags:
                raise AgentHubError(
                    "MEMORY_SCOPE_CONFLICT", "Memory already has a different scope.", 409
                )
        existing = await session.scalar(
            select(WorkspaceMemory).where(
                WorkspaceMemory.workspace_id == workspace_id,
                WorkspaceMemory.agent_id == agent_id,
                WorkspaceMemory.owner_user_id == owner_user_id,
                WorkspaceMemory.status == ACTIVE,
                WorkspaceMemory.content_hash == digest,
            )
        )
        if existing is not None:
            if (
                existing.condition != condition
                or existing.scope_tags != scope_tags
                or (
                    (condition or scope_tags)
                    and expires_at is not None
                    and existing.expires_at != expires_at
                )
            ):
                raise AgentHubError(
                    "MEMORY_SCOPE_CONFLICT", "Memory already has a different scope.", 409
                )
            existing.salience += 1
            if expires_at is not None:
                existing.expires_at = expires_at
            await session.commit()
            await session.refresh(existing)
            return safe_memory_view(existing)

        row = WorkspaceMemory(
            id=uuid4(),
            workspace_id=workspace_id,
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            thread_id=None,
            source_run_id=None,
            content=normalized_content,
            content_hash=digest,
            kind=normalized_kind,
            status=ACTIVE,
            expires_at=expires_at,
            condition=condition,
            scope_tags=scope_tags,
            provenance={"source": "manual", "created_by": str(owner_user_id)},
        )
        session.add(row)
        await session.flush()

        to_supersede: list[UUID] = []
        if explicit_target is not None and explicit_target.status == ACTIVE:
            to_supersede.append(explicit_target.id)
        if normalized_kind in _CONFLICT_CHECK_KINDS:
            peers = list(
                (
                    await session.scalars(
                        select(WorkspaceMemory).where(
                            WorkspaceMemory.workspace_id == workspace_id,
                            WorkspaceMemory.agent_id == agent_id,
                            WorkspaceMemory.owner_user_id == owner_user_id,
                            WorkspaceMemory.status == ACTIVE,
                            WorkspaceMemory.condition == condition,
                            WorkspaceMemory.scope_tags == scope_tags,
                            WorkspaceMemory.kind == normalized_kind,
                            WorkspaceMemory.id != row.id,
                        )
                    )
                ).all()
            )
            for conflict_id in _detect_conflicting_ids(
                normalized_content, peers, semantic_scorer=None
            ):
                if conflict_id not in to_supersede:
                    to_supersede.append(conflict_id)

        if to_supersede:
            await session.execute(
                update(WorkspaceMemory)
                .where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.id.in_(to_supersede),
                    WorkspaceMemory.status == ACTIVE,
                )
                .values(status=SUPERSEDED, superseded_by_id=row.id)
            )

        await SqlAlchemyMemoryStore._govern_active_memories(
            session,
            workspace_id=workspace_id,
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            max_active=MAX_ACTIVE_MEMORIES_PER_OWNER,
            now=now,
        )
        await session.commit()
        await session.refresh(row)
        return row

    async def invalidate(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        agent_id: UUID,
        memory_id: UUID,
    ) -> WorkspaceMemory:
        self._require_any_permission(context, "agent_run", "agent_edit")
        memory = await self._require_memory(
            session, context, agent_id=agent_id, memory_id=memory_id
        )
        if memory.owner_user_id is None:
            self._require_permission(context, "agent_edit")
        if memory.status == INVALIDATED:
            return safe_memory_view(memory)
        if memory.status != ACTIVE:
            raise AgentHubError(
                "MEMORY_NOT_ACTIVE", "Only active memories can be invalidated.", 409
            )
        await session.execute(
            update(WorkspaceMemory)
            .where(
                WorkspaceMemory.workspace_id == memory.workspace_id,
                WorkspaceMemory.id == memory.id,
            )
            .values(status=INVALIDATED)
        )
        await session.commit()
        await session.refresh(memory)
        return safe_memory_view(memory)

    async def reactivate(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        agent_id: UUID,
        memory_id: UUID,
    ) -> WorkspaceMemory:
        self._require_any_permission(context, "agent_run", "agent_edit")
        memory = await self._require_memory(
            session, context, agent_id=agent_id, memory_id=memory_id
        )
        if memory.owner_user_id is None:
            self._require_permission(context, "agent_edit")
        if (
            memory.status != INVALIDATED
            or memory.superseded_by_id is not None
            or any(key in (memory.provenance or {}) for key in ("archived_at", "archived_reason"))
        ):
            raise AgentHubError(
                "MEMORY_NOT_INVALIDATED",
                "Only an invalidated memory can be reactivated.",
                409,
            )
        try:
            await session.execute(
                update(WorkspaceMemory)
                .where(
                    WorkspaceMemory.workspace_id == memory.workspace_id,
                    WorkspaceMemory.id == memory.id,
                )
                .values(status=ACTIVE, superseded_by_id=None)
            )
            await session.commit()
        except IntegrityError:
            # A person may have recreated this statement while it was off.
            # Reactivating would put two identical ACTIVE rows in front of the
            # model, which is exactly what the partial unique index prevents.
            await session.rollback()
            raise AgentHubError(
                "MEMORY_ALREADY_ACTIVE",
                "An identical memory is already active for this agent.",
                409,
            ) from None
        await session.refresh(memory)
        return safe_memory_view(memory)

    # -- internals ---------------------------------------------------------

    async def _require_agent(
        self, session: AsyncSession, *, workspace_id: UUID, agent_id: UUID
    ) -> None:
        exists = await session.scalar(
            select(Agent.id).where(Agent.workspace_id == workspace_id, Agent.id == agent_id)
        )
        if exists is None:
            raise AgentHubError("AGENT_NOT_FOUND", "The agent was not found.", 404)

    async def _require_memory(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        agent_id: UUID,
        memory_id: UUID,
    ) -> WorkspaceMemory:
        workspace_id = UUID(context.workspace_id)
        owner_user_id = self._require_user_id(context)
        await self._require_agent(session, workspace_id=workspace_id, agent_id=agent_id)
        memory = await session.scalar(
            select(WorkspaceMemory)
            .where(
                WorkspaceMemory.workspace_id == workspace_id,
                WorkspaceMemory.agent_id == agent_id,
                WorkspaceMemory.owner_user_id == owner_user_id,
                WorkspaceMemory.id == memory_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if memory is None:
            # 404 rather than 403 even when the row exists in another
            # workspace: a distinguishable error is an existence oracle.
            raise AgentHubError("MEMORY_NOT_FOUND", "The memory was not found.", 404)
        return memory

    @staticmethod
    def _require_user_id(context: WorkspaceExecutionContext) -> UUID:
        if not context.user_id:
            raise AgentHubError("FORBIDDEN", "A user identity is required for memory access.", 403)
        return UUID(context.user_id)

    @staticmethod
    def _require_permission(context: WorkspaceExecutionContext, permission: str) -> None:
        if permission not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _require_any_permission(context: WorkspaceExecutionContext, *permissions: str) -> None:
        if not any(permission in context.permissions for permission in permissions):
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)


__all__ = ["MAX_PAGE_SIZE", "MAX_SEARCH_LENGTH", "MemoryAdminService", "MemoryPage"]
