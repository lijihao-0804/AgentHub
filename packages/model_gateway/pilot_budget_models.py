"""Persistent scope and receipts for the isolated support release budget."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base


class SupportPilotBudget(Base):
    __tablename__ = "support_pilot_budgets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_support_pilot_workspace",
            ondelete="RESTRICT",
        ),
        CheckConstraint("pilot_slot = 1", name="ck_support_pilot_single_slot"),
        CheckConstraint(
            "(metered_basis IS NULL AND metered_input_rate IS NULL AND "
            "metered_output_rate IS NULL) OR "
            "(metered_basis IS NOT NULL AND metered_input_rate IS NOT NULL AND "
            "metered_output_rate IS NOT NULL AND metered_input_rate >= 0 AND "
            "metered_output_rate >= 0 AND metered_input_rate <> 'NaN'::numeric AND "
            "metered_output_rate <> 'NaN'::numeric)",
            name="ck_support_pilot_metered_rates",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(SQLUuid, primary_key=True)
    pilot_slot: Mapped[int] = mapped_column(
        Integer, nullable=False, unique=True, server_default=text("1")
    )
    attestation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    metered_basis: Mapped[str | None] = mapped_column(String(256))
    prior_metered_bases: Mapped[list[str]] = mapped_column(
        ARRAY(String(256)), server_default=text("'{}'"), nullable=False
    )
    metered_input_rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    metered_output_rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SupportPilotRun(Base):
    __tablename__ = "support_pilot_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["support_pilot_budgets.workspace_id"],
            name="fk_support_pilot_run_budget",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "run_id"],
            ["agent_runs.workspace_id", "agent_runs.id"],
            name="fk_support_pilot_run_scope",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "stage IN ('DEV', 'HOLDOUT', 'RESERVE')", name="ck_support_pilot_run_stage"
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(SQLUuid, primary_key=True)
    run_id: Mapped[UUID] = mapped_column(SQLUuid, primary_key=True)
    stage: Mapped[str] = mapped_column(String(8), nullable=False)


class SupportPilotReceipt(Base):
    __tablename__ = "support_pilot_receipts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "run_id"],
            ["support_pilot_runs.workspace_id", "support_pilot_runs.run_id"],
            name="fk_support_pilot_receipt_run",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "run_id", "attempt_identity"],
            [
                "run_budget_attempts.workspace_id",
                "run_budget_attempts.run_id",
                "run_budget_attempts.attempt_identity",
            ],
            name="fk_support_pilot_receipt_attempt",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND "
            "(cached_tokens IS NULL OR (cached_tokens >= 0 AND cached_tokens <= input_tokens))",
            name="ck_support_pilot_receipt_usage",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(SQLUuid, primary_key=True)
    run_id: Mapped[UUID] = mapped_column(SQLUuid, primary_key=True)
    attempt_identity: Mapped[str] = mapped_column(String(128), primary_key=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cached_tokens: Mapped[int | None] = mapped_column(Integer)
    provider_response_id: Mapped[str] = mapped_column(String(256), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
