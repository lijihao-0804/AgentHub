"""Thread safeguards evaluated inside the caller's transaction."""

from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class ThreadProtectionPort(Protocol):
    """Raise on protected operations. Never commit or roll back the supplied session."""

    async def require_deletable(
        self, session: AsyncSession, *, workspace_id: UUID, thread_id: UUID
    ) -> None: ...

    async def require_standard_submission(
        self, session: AsyncSession, *, workspace_id: UUID, thread_id: UUID
    ) -> None:
        """Reject threads reserved for a dedicated executor, including replays."""
        ...

    async def require_turn_opening(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        thread_id: UUID,
        executor_id: UUID | None,
        client_token: str,
        user_input: str,
    ) -> None:
        """Budgeted threads accept only the executor's reserved turn."""
        ...
