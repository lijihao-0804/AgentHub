"""Voice accounting only. No speech, prompts, provider IDs or bearer credentials."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class VoiceDailyTotal(Base):
    """One global counter even when the caller sees only workspace-local turns."""

    __tablename__ = "voice_daily_totals"
    __table_args__ = (CheckConstraint("charged_cny >= 0", name="ck_voice_total_nonnegative"),)

    budget_day: Mapped[date] = mapped_column(primary_key=True)
    charged_cny: Mapped[Decimal] = mapped_column(Numeric(28, 10))


class VoiceTurn(Base):
    __tablename__ = "voice_turns"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "agent_version_id"],
            ["agent_versions.workspace_id", "agent_versions.id"],
            name="fk_voice_version",
        ),
        UniqueConstraint("workspace_id", "subject_id", "request_key_hash", name="uq_voice_request"),
        Index(
            "uq_voice_active",
            "workspace_id",
            "subject_id",
            unique=True,
            postgresql_where=text("status = 'RESERVED'"),
        ),
        Index("ix_voice_subject_day", "workspace_id", "subject_id", "budget_day"),
        Index("ix_voice_version_created", "workspace_id", "agent_version_id", "created_at"),
        CheckConstraint(
            "reserved_cny > 0 AND charged_cny >= 0 AND estimated_cny >= 0", name="ck_voice_amounts"
        ),
        CheckConstraint(
            "(status = 'RESERVED' AND finished_at IS NULL) OR "
            "(status IN ('SUCCEEDED','FAILED','CANCELLED','UNKNOWN_OUTCOME') "
            "AND finished_at IS NOT NULL)",
            name="ck_voice_state",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID]
    subject_id: Mapped[UUID]
    conversation_id: Mapped[UUID]
    thread_id: Mapped[UUID]
    agent_version_id: Mapped[UUID]
    request_key_hash: Mapped[str] = mapped_column(String(64))
    profile_hash: Mapped[str] = mapped_column(String(64))
    budget_day: Mapped[date]
    status: Mapped[str] = mapped_column(String(16))
    reserved_cny: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    estimated_cny: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    charged_cny: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
