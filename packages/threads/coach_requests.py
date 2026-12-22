"""Bind a Coach submission token to a digest without retaining its attachments."""

import re
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, String, Uuid, bindparam, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.threads.coach_models import CoachBinding
from packages.threads.models import ThreadTurn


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
    if (
        not isinstance(client_token, str)
        or not re.fullmatch("[0-9a-f]{32}", client_token)
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
    ):
        raise AgentHubError("INVALID_COACH_REQUEST", "Invalid Coach request identity.", 422)

    workspace_id = UUID(context.workspace_id)
    async with factory.begin() as session:
        # Never adopt a pre-existing Turn with a missing reservation. Its text
        # alone cannot prove the original attachment, grant or proposal digest.
        workspace = bindparam("workspace_id", workspace_id)
        thread = bindparam("thread_id", thread_id)
        token = bindparam("client_token", client_token)
        # The caller authenticated the subject against this unique thread. Lock the
        # same binding as CoachBindings.revoke until commit. SQLite omits FOR SHARE
        # but still evaluates the live predicate within the INSERT statement.
        live = (
            select(CoachBinding.thread_id)
            .where(
                CoachBinding.workspace_id == workspace,
                CoachBinding.thread_id == thread,
                CoachBinding.revoked_at.is_(None),
            )
            .with_for_update(read=True)
        )
        existing_turn = select(ThreadTurn.id).where(
            ThreadTurn.workspace_id == workspace,
            ThreadTurn.thread_id == thread,
            ThreadTurn.client_token == token,
        )
        stored = await session.scalar(
            insert(CoachRequest)
            .from_select(
                ["workspace_id", "thread_id", "client_token", "digest"],
                live.with_only_columns(workspace, thread, token, bindparam("digest", digest)).where(
                    ~existing_turn.exists()
                ),
            )
            .on_conflict_do_nothing(index_elements=["workspace_id", "thread_id", "client_token"])
            .returning(CoachRequest.digest)
        )
        if stored is None:
            # An existing Turn can short-circuit the INSERT before it locks a row.
            # Do not disclose even a digest conflict after revocation.
            if (await session.execute(live)).scalar_one_or_none() is None:
                raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)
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
