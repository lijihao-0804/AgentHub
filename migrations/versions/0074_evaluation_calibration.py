"""V2-4 rubric versions + judge calibration runs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0074_evaluation_calibration"
down_revision = "0073_evaluation_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_rubric_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("version", sa.String(length=32), nullable=False),
        sa.Column(
            "dimensions", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "anchors", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "output_schema",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("reference_required", sa.Boolean(), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_rubric_versions_workspace",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "workspace_id", "name", "version", name="uq_eval_rubric_versions_name_version"
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_rubric_versions_workspace_id"),
    )
    op.create_table(
        "evaluation_judge_calibration_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rubric_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "judge_config",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("dataset_hash", sa.String(length=64), nullable=False),
        sa.Column("human_labels_version", sa.String(length=64), nullable=False),
        sa.Column("method_version", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "metrics", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("report_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "rubric_version_id"],
            ["evaluation_rubric_versions.workspace_id", "evaluation_rubric_versions.id"],
            name="fk_eval_judge_calibration_rubric",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT','LABELING','ADJUDICATED','CALIBRATED','REJECTED')",
            name="ck_eval_judge_calibration_status",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_judge_calibration_workspace_id"),
    )
    op.create_index(
        "ix_eval_judge_calibration_rubric",
        "evaluation_judge_calibration_runs",
        ["workspace_id", "rubric_version_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_eval_judge_calibration_rubric", table_name="evaluation_judge_calibration_runs"
    )
    op.drop_table("evaluation_judge_calibration_runs")
    op.drop_table("evaluation_rubric_versions")
