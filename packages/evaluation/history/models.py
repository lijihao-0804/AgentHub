"""Append-only evaluation scoring runs (V2-5, D06)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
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


class EvaluationScoringRun(Base):
    """A RESCORE revision over an existing experiment run's saved evidence. Never overwrites."""

    __tablename__ = "evaluation_scoring_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_scoring_runs_workspace",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "state IN ('PENDING','COMPLETED','FAILED')", name="ck_eval_scoring_runs_state"
        ),
        UniqueConstraint(
            "workspace_id",
            "source_experiment_run_id",
            "revision",
            name="uq_eval_scoring_runs_source_revision",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_scoring_runs_workspace_id"),
        Index("ix_eval_scoring_runs_source", "workspace_id", "source_experiment_run_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    source_experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    profile_version_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    profile_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    evidence_snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    method_version: Mapped[str] = mapped_column(String(32), nullable=False)
    supersedes_scoring_run_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    metrics_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
