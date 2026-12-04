"""V2-5c HOLDOUT exposure budgets."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0076_evaluation_holdout_budgets"
down_revision = "0075_evaluation_scoring_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_holdout_budgets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dataset_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("release_cycle", sa.String(length=64), nullable=False),
        sa.Column("max_exposures", sa.Integer(), nullable=False),
        sa.Column("used_exposures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_holdout_budgets_workspace",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "dataset_version_id",
            "release_cycle",
            name="uq_eval_holdout_budgets_scope",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_holdout_budgets_workspace_id"),
    )


def downgrade() -> None:
    op.drop_table("evaluation_holdout_budgets")
