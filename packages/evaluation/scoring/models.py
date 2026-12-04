"""EvaluationProfile / ProfileVersion persistence (V2-3a)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class EvaluationProfile(Base):
    __tablename__ = "evaluation_profiles"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_profiles_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_profiles_workspace_id"),
        UniqueConstraint("workspace_id", "name", name="uq_eval_profiles_name"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    domain: Mapped[str | None] = mapped_column(String(64))
    task_kind: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationProfileVersion(Base):
    __tablename__ = "evaluation_profile_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "profile_id"],
            ["evaluation_profiles.workspace_id", "evaluation_profiles.id"],
            name="fk_eval_profile_versions_profile",
            ondelete="CASCADE",
        ),
        CheckConstraint("status IN ('DRAFT','PUBLISHED')", name="ck_eval_profile_versions_status"),
        UniqueConstraint(
            "workspace_id", "profile_id", "revision", name="uq_eval_profile_versions_rev"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_profile_versions_workspace_id"),
        Index("ix_eval_profile_versions_profile", "workspace_id", "profile_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    profile_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    scorers: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sql_text("'[]'::jsonb")
    )
    success_requirements: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    safety_requirements: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    quality_weights: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    quality_threshold: Mapped[Decimal | None] = mapped_column(Numeric(6, 4))
    missing_policy: Mapped[str] = mapped_column(
        String(48), nullable=False, default="REQUIRED_UNKNOWN_IS_INCONCLUSIVE"
    )
    aggregation: Mapped[str] = mapped_column(
        String(48), nullable=False, default="HARD_AND_WEIGHTED_SOFT"
    )
    evidence_requirements: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    profile_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
