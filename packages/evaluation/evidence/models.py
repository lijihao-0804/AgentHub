"""Evaluation evidence models (V2-2, D02).

Append-only evidence records + immutable assessment revisions. `verified_evidence_level` is a
server-derived projection; there is no user write path for it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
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


class EvaluationEvidenceRecord(Base):
    __tablename__ = "evaluation_evidence_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_evidence_records_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_evidence_records_workspace_id"),
        UniqueConstraint("workspace_id", "dedup_key", name="uq_eval_evidence_records_dedup"),
        Index("ix_eval_evidence_records_run", "workspace_id", "experiment_run_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    case_result_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    agent_run_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_service: Mapped[str] = mapped_column(String(64), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    source_revision: Mapped[str | None] = mapped_column(String(128))
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    payload_safe_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(16), nullable=False, default="v1")
    trust_domain: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    dedup_key: Mapped[str] = mapped_column(String(160), nullable=False)
    producer_identity: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="RECORDED")


class EvaluationEvidenceAssessment(Base):
    __tablename__ = "evaluation_evidence_assessments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_evidence_assessments_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_evidence_assessments_workspace_id"),
        Index("ix_eval_evidence_assessments_run", "workspace_id", "experiment_run_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    experiment_run_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    case_result_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    supersedes_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    verifier_version: Mapped[str] = mapped_column(String(32), nullable=False)
    facts_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    assessment_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    dimensions: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    verified_level: Mapped[str] = mapped_column(String(32), nullable=False)
    coverage: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    missing_reason: Mapped[str | None] = mapped_column(Text)
    conflict_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
