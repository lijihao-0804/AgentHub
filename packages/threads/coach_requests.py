"""Bind a Coach submission token to a digest without retaining its attachments."""

import re
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, String, Uuid, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext


class CoachRequest(Base):
    __tablename__ = "coach_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "thread_id"],
            ["agent_threads.workspace_id", "agent_threads.id"],
            name="fk_coach_requests_thread_workspace",
            ondelete="CASCADE",
        ),
        CheckConstraint("client_token ~ '^[0-9a-f]{32}$'", name="ck_coach_requests_client_token"),
        CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="ck_coach_requests_digest"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    thread_id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    client_token: Mapped[str] = mapped_column(String(32), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)


async def reserve_request(
    factory: async_sessionmaker[AsyncSession],
    context: WorkspaceExecutionContext,
    *,
    thread_id: UUID,
    client_token: str,
    digest: str,
) -> None:
    """Reserve before opening a turn, after the caller verifies Coach ownership."""
    if not re.fullmatch("[0-9a-f]{32}", client_token) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise AgentHubError("INVALID_COACH_REQUEST", "Invalid Coach request identity.", 422)

    workspace_id = UUID(context.workspace_id)
    async with factory.begin() as session:
        stored = await session.scalar(
            insert(CoachRequest)
            .values(
                workspace_id=workspace_id,
                thread_id=thread_id,
                client_token=client_token,
                digest=digest,
            )
            .on_conflict_do_nothing(index_elements=["workspace_id", "thread_id", "client_token"])
            .returning(CoachRequest.digest)
        )
        if stored is None:
            # A separate READ COMMITTED statement sees a concurrent winner.
            stored = await session.scalar(
                select(CoachRequest.digest).where(
                    CoachRequest.workspace_id == workspace_id,
                    CoachRequest.thread_id == thread_id,
                    CoachRequest.client_token == client_token,
                )
            )
        if stored != digest:
            raise AgentHubError(
                "THREAD_TURN_IDEMPOTENCY_CONFLICT",
                "The submission token is already bound to different input.",
                409,
            )
