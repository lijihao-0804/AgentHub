"""HOLDOUT exposure budget (V2-5c, D10). Enforced atomically, not just recorded."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base

MAX_HOLDOUT_EXPOSURES = 2_147_483_647
"""PostgreSQL INTEGER upper bound used by evaluation_holdout_budgets.max_exposures."""

FORMAL_HOLDOUT_RELEASE_CYCLE = "FORMAL_HOLDOUT"
LEGACY_HOLDOUT_RELEASE_CYCLES = frozenset({"HOLDOUT_VALIDATION", "RELEASE_GATE"})


class EvaluationHoldoutBudget(Base):
    __tablename__ = "evaluation_holdout_budgets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_holdout_budgets_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "workspace_id",
            "dataset_version_id",
            "release_cycle",
            name="uq_eval_holdout_budgets_scope",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_eval_holdout_budgets_workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    dataset_version_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    release_cycle: Mapped[str] = mapped_column(String(64), nullable=False)
    max_exposures: Mapped[int] = mapped_column(Integer, nullable=False)
    used_exposures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
