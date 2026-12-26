"""Site-owned conversation identities reserved before creating AgentHub threads."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKeyConstraint, Index, UniqueConstraint, Uuid, func, select
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class CoachBinding(Base):
    """Revocation retains the original reservation, including its subject."""

    __tablename__ = "coach_bindings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "agent_id"],
            ["agents.workspace_id", "agents.id"],
            name="fk_coach_bindings_agent_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["actor_id"], ["users.id"], name="fk_coach_bindings_actor", ondelete="RESTRICT"
        ),
        UniqueConstraint("thread_id", name="uq_coach_bindings_thread_id"),
        Index("ix_coach_bindings_workspace_subject", "workspace_id", "subject_id"),
        Index("ix_coach_bindings_workspace_agent", "workspace_id", "agent_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    conversation_id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    subject_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    agent_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    actor_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    # The winning insert creates the thread later in the same transaction.
    thread_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def thread_scope(thread_id, *, coach_only: bool = False, cleanup: bool = False):
    """Exclude every reserved id from ordinary surfaces, even after revocation.

    A reservation has a globally unique thread_id. Only an already authenticated
    Coach caller can select the other side. It must still verify the subject.
    Revocation cleanup may cancel an existing producer after losing read access.
    """
    reserved = (
        select(CoachBinding.thread_id)
        .where(CoachBinding.thread_id == thread_id)
        .correlate_except(CoachBinding)
    )
    if not coach_only:
        # A partially restored database can retain the submission ledger
        # even if its binding is missing. It must not become public history.
        from packages.threads.coach_requests import CoachRequest

        recorded = (
            select(CoachRequest.thread_id)
            .where(CoachRequest.thread_id == thread_id)
            .correlate_except(CoachRequest)
        )
        return ~reserved.exists() & ~recorded.exists()
    if not cleanup:
        reserved = reserved.where(CoachBinding.revoked_at.is_(None))
    return reserved.exists()
