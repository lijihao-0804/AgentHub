"""V2-5 append-only scoring runs + gate decision version-link columns."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0075_evaluation_scoring_runs"
down_revision = "0074_evaluation_calibration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_scoring_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_experiment_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("profile_version_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("profile_hash", sa.String(length=64), nullable=False),
        sa.Column("evidence_snapshot_hash", sa.String(length=64), nullable=False),
        sa.Column("method_version", sa.String(length=32), nullable=False),
        sa.Column("supersedes_scoring_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "metrics_snapshot",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_scoring_runs_workspace",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "state IN ('PENDING','COMPLETED','FAILED')", name="ck_eval_scoring_runs_state"
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "source_experiment_run_id",
            "revision",
            name="uq_eval_scoring_runs_source_revision",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_scoring_runs_workspace_id"),
    )
    op.create_index(
        "ix_eval_scoring_runs_source",
        "evaluation_scoring_runs",
        ["workspace_id", "source_experiment_run_id"],
    )
    op.add_column(
        "evaluation_release_gate_decisions",
        sa.Column("supersedes_decision_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "evaluation_release_gate_decisions",
        sa.Column("evidence_assessment_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "evaluation_release_gate_decisions",
        sa.Column("evidence_assessment_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "evaluation_release_gate_decisions",
        sa.Column("scoring_run_id", postgresql.UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("evaluation_release_gate_decisions", "scoring_run_id")
    op.drop_column("evaluation_release_gate_decisions", "evidence_assessment_hash")
    op.drop_column("evaluation_release_gate_decisions", "evidence_assessment_id")
    op.drop_column("evaluation_release_gate_decisions", "supersedes_decision_id")
    op.drop_index("ix_eval_scoring_runs_source", table_name="evaluation_scoring_runs")
    op.drop_table("evaluation_scoring_runs")
