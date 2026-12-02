"""Persist shared support pilot scope, Run stage bindings and attempt receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0064_support_pilot_budget"
down_revision = "0063_agent_release_gate"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "support_pilot_budgets",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("pilot_slot", sa.Integer(), nullable=False, unique=True, server_default="1"),
        sa.Column("attestation_id", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_support_pilot_workspace",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("pilot_slot = 1", name="ck_support_pilot_single_slot"),
    )
    op.create_table(
        "support_pilot_runs",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("stage", sa.String(8), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["support_pilot_budgets.workspace_id"],
            name="fk_support_pilot_run_budget",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "run_id"],
            ["agent_runs.workspace_id", "agent_runs.id"],
            name="fk_support_pilot_run_scope",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "stage IN ('DEV', 'HOLDOUT', 'RESERVE')", name="ck_support_pilot_run_stage"
        ),
    )
    op.create_table(
        "support_pilot_receipts",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("attempt_identity", sa.String(128), primary_key=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cached_tokens", sa.Integer()),
        sa.Column("provider_response_id", sa.String(256), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "run_id"],
            ["support_pilot_runs.workspace_id", "support_pilot_runs.run_id"],
            name="fk_support_pilot_receipt_run",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "run_id", "attempt_identity"],
            [
                "run_budget_attempts.workspace_id",
                "run_budget_attempts.run_id",
                "run_budget_attempts.attempt_identity",
            ],
            name="fk_support_pilot_receipt_attempt",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND "
            "(cached_tokens IS NULL OR (cached_tokens >= 0 AND cached_tokens <= input_tokens))",
            name="ck_support_pilot_receipt_usage",
        ),
    )


def downgrade() -> None:
    op.drop_table("support_pilot_receipts")
    op.drop_table("support_pilot_runs")
    op.drop_table("support_pilot_budgets")
