"""Judge calibration persistence (V2-4, D05)."""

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
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class RubricVersion(Base):
    __tablename__ = "evaluation_rubric_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_rubric_versions_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "workspace_id", "name", "version", name="uq_eval_rubric_versions_name_version"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_rubric_versions_workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    dimensions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    anchors: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    output_schema: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    reference_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class JudgeCalibrationRun(Base):
    __tablename__ = "evaluation_judge_calibration_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "rubric_version_id"],
            ["evaluation_rubric_versions.workspace_id", "evaluation_rubric_versions.id"],
            name="fk_eval_judge_calibration_rubric",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('DRAFT','LABELING','ADJUDICATED','CALIBRATED','REJECTED')",
            name="ck_eval_judge_calibration_status",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_judge_calibration_workspace_id"),
        Index("ix_eval_judge_calibration_rubric", "workspace_id", "rubric_version_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    rubric_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    judge_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    dataset_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    human_labels_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    method_version: Mapped[str] = mapped_column(String(32), nullable=False, default="judge-cal-v1")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    metrics: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    report_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_set: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    drift_checks: Mapped[list[Any] | None] = mapped_column(JSONB)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
