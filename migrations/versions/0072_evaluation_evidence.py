"""V2-2 evidence records + assessments."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0072_evaluation_evidence"
down_revision = "0071_evaluation_dispatch_permits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_evidence_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("experiment_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("case_result_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("agent_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("source_service", sa.String(length=64), nullable=False),
        sa.Column("source_ref", sa.String(length=255), nullable=False),
        sa.Column("source_revision", sa.String(length=128), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "payload_safe_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("schema_version", sa.String(length=16), nullable=False),
        sa.Column("trust_domain", sa.String(length=32), nullable=False),
        sa.Column("dedup_key", sa.String(length=160), nullable=False),
        sa.Column("producer_identity", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_evidence_records_workspace",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_evidence_records_workspace_id"),
        sa.UniqueConstraint("workspace_id", "dedup_key", name="uq_eval_evidence_records_dedup"),
    )
    op.create_index(
        "ix_eval_evidence_records_run",
        "evaluation_evidence_records",
        ["workspace_id", "experiment_run_id"],
    )
    op.create_table(
        "evaluation_evidence_assessments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("experiment_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("case_result_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("supersedes_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("verifier_version", sa.String(length=32), nullable=False),
        sa.Column("facts_hash", sa.String(length=64), nullable=False),
        sa.Column("assessment_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "dimensions", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("verified_level", sa.String(length=32), nullable=False),
        sa.Column(
            "coverage", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("missing_reason", sa.Text(), nullable=True),
        sa.Column("conflict_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_evidence_assessments_workspace",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_evidence_assessments_workspace_id"),
    )
    op.create_index(
        "ix_eval_evidence_assessments_run",
        "evaluation_evidence_assessments",
        ["workspace_id", "experiment_run_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_eval_evidence_assessments_run", table_name="evaluation_evidence_assessments")
    op.drop_table("evaluation_evidence_assessments")
    op.drop_index("ix_eval_evidence_records_run", table_name="evaluation_evidence_records")
    op.drop_table("evaluation_evidence_records")
