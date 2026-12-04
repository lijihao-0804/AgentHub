"""V2-6 online evaluation policies + samples."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0078_evaluation_online"
down_revision = "0077_gate_decision_method"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_online_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("sample_rate_bps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("salt", sa.String(length=64), nullable=False),
        sa.Column(
            "scorers", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_online_policies_workspace",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT','PUBLISHED')", name="ck_eval_online_policies_status"
        ),
        sa.UniqueConstraint("workspace_id", "name", name="uq_eval_online_policies_name"),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_online_policies_workspace_id"),
    )
    op.create_table(
        "evaluation_online_samples",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("thread_id", sa.String(length=64), nullable=False),
        sa.Column("included", sa.Boolean(), nullable=False),
        sa.Column("inclusion_bucket", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column(
            "scores", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_id"],
            ["evaluation_online_policies.workspace_id", "evaluation_online_policies.id"],
            name="fk_eval_online_samples_policy",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "workspace_id", "policy_id", "source_run_id", name="uq_eval_online_samples_run"
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_online_samples_workspace_id"),
    )
    op.create_index(
        "ix_eval_online_samples_policy", "evaluation_online_samples", ["workspace_id", "policy_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_eval_online_samples_policy", table_name="evaluation_online_samples")
    op.drop_table("evaluation_online_samples")
    op.drop_table("evaluation_online_policies")
