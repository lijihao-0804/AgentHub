"""Site-owned conversation identities reserved before creating AgentHub threads."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKeyConstraint, Index, UniqueConstraint, Uuid, func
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
