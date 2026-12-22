"""Durable coach reservations. The caller authenticates the configured service account."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import event
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import with_loader_criteria

from packages.control_plane.rbac import resolve_permissions
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext

from .coach_models import CoachBinding

_on_revoked: ContextVar[Callable[[UUID], None] | None] = ContextVar(
    "coach_revocation_listener", default=None
)


@contextmanager
def notify_on_revoke(listener: Callable[[UUID], None]) -> Iterator[None]:
    """Scope the local notification to one authenticated revocation transaction."""
    token = _on_revoked.set(listener)
    try:
        yield
    finally:
        _on_revoked.reset(token)


def _missing() -> AgentHubError:
    return AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)


def _identity(
    context: WorkspaceExecutionContext, subject_id: UUID, agent_id: UUID, conversation_id: UUID
) -> tuple[UUID, UUID]:
    if context.execution_origin != "API" or not all(
        isinstance(key, UUID) and key.int for key in (subject_id, agent_id, conversation_id)
    ):
        raise _missing()
    roles = resolve_permissions(context.organization.org_role, context.workspace_role)
    if "agent_run" not in roles or "agent_run" not in context.permissions:
        raise _missing()
    try:
        workspace_id = UUID(context.workspace_id)
        actor_id = UUID(context.user_id or "")
    except (TypeError, ValueError, AttributeError):
        raise _missing() from None
    if not workspace_id.int or not actor_id.int:
        raise _missing()
    return workspace_id, actor_id


class CoachBindings:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def reserve(
        self,
        context: WorkspaceExecutionContext,
        *,
        subject_id: UUID,
        agent_id: UUID,
        conversation_id: UUID,
    ) -> UUID:
        workspace_id, actor_id = _identity(context, subject_id, agent_id, conversation_id)
        async with self._sessions.begin() as session:
            statement = (
                insert(CoachBinding)
                .values(
                    workspace_id=workspace_id,
                    conversation_id=conversation_id,
                    thread_id=uuid4(),
                    actor_id=actor_id,
                    subject_id=subject_id,
                    agent_id=agent_id,
                )
                .on_conflict_do_nothing(
                    index_elements=[CoachBinding.workspace_id, CoachBinding.conversation_id]
                )
                .returning(CoachBinding.thread_id)
            )
            created = await session.scalar(statement)
            if created is not None:
                return created
            # A separate READ COMMITTED statement sees the winning concurrent insert.
            return await self._existing(
                session, workspace_id, conversation_id, actor_id, subject_id, agent_id
            )

    async def require(
        self,
        context: WorkspaceExecutionContext,
        *,
        subject_id: UUID,
        agent_id: UUID,
        conversation_id: UUID,
    ) -> UUID:
        workspace_id, actor_id = _identity(context, subject_id, agent_id, conversation_id)
        async with self._sessions() as session:
            return await self._existing(
                session, workspace_id, conversation_id, actor_id, subject_id, agent_id
            )

    async def revoke(
        self,
        context: WorkspaceExecutionContext,
        *,
        subject_id: UUID,
        agent_id: UUID,
        conversation_id: UUID,
    ) -> UUID:
        workspace_id, actor_id = _identity(context, subject_id, agent_id, conversation_id)
        async with self._sessions.begin() as session:
            thread_id = await self._existing(
                session, workspace_id, conversation_id, actor_id, subject_id, agent_id, revoke=True
            )
            # AsyncSession commits in a shielded task. The requester can be cancelled
            # before it resumes, even though the database has committed the revocation.
            listener = _on_revoked.get()
            sync_session = getattr(session, "sync_session", None)
            if listener is not None and sync_session is not None:
                event.listen(sync_session, "after_commit", lambda _: listener(thread_id), once=True)
            return thread_id

    @staticmethod
    async def _existing(
        session: AsyncSession,
        workspace_id: UUID,
        conversation_id: UUID,
        actor_id: UUID,
        subject_id: UUID,
        agent_id: UUID,
        *,
        revoke: bool = False,
    ) -> UUID:
        key = {"workspace_id": workspace_id, "conversation_id": conversation_id}
        if revoke:
            # Scope the lock itself. A foreign DELETE must not lock the owner's row.
            owner = with_loader_criteria(
                CoachBinding,
                (CoachBinding.actor_id == actor_id)
                & (CoachBinding.subject_id == subject_id)
                & (CoachBinding.agent_id == agent_id),
            )
            binding = await session.get(CoachBinding, key, with_for_update=True, options=[owner])
        else:
            binding = await session.get(CoachBinding, key, with_for_update=False)
        if (
            binding is None
            or binding.workspace_id != workspace_id
            or binding.conversation_id != conversation_id
            or binding.actor_id != actor_id
            or binding.subject_id != subject_id
            or binding.agent_id != agent_id
            or not isinstance(binding.thread_id, UUID)
            or not binding.thread_id.int
        ):
            raise _missing()
        if binding.revoked_at is not None:
            if not revoke:
                raise _missing()
        elif revoke:
            binding.revoked_at = datetime.now(UTC)
        return binding.thread_id
