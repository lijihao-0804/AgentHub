"""Online evaluation models (V2-6, D08). Observe-only, default disabled."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class EvaluationOnlinePolicy(Base):
    __tablename__ = "evaluation_online_policies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_online_policies_workspace",
            ondelete="CASCADE",
        ),
        CheckConstraint("status IN ('DRAFT','PUBLISHED')", name="ck_eval_online_policies_status"),
        CheckConstraint(
            "(status = 'PUBLISHED') = (published_at IS NOT NULL)",
            name="ck_eval_online_policy_publication",
        ),
        UniqueConstraint("workspace_id", "name", name="uq_eval_online_policies_name"),
        UniqueConstraint("workspace_id", "id", name="uq_eval_online_policies_workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    sample_rate_bps: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    scorers: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationOnlineSample(Base):
    __tablename__ = "evaluation_online_samples"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["evaluation_online_policies.workspace_id", "evaluation_online_policies.id"],
            name="fk_eval_online_samples_policy",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "workspace_id", "policy_id", "source_run_id", name="uq_eval_online_samples_run"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_online_samples_workspace_id"),
        Index("ix_eval_online_samples_policy", "workspace_id", "policy_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    policy_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    source_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    thread_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    included: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    inclusion_bucket: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="SAMPLED")
    scores: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
