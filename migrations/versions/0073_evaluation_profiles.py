"""V2-3a evaluation profiles + profile versions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0073_evaluation_profiles"
down_revision = "0072_evaluation_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("domain", sa.String(length=64), nullable=True),
        sa.Column("task_kind", sa.String(length=64), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_profiles_workspace",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_profiles_workspace_id"),
        sa.UniqueConstraint("workspace_id", "name", name="uq_eval_profiles_name"),
    )
    op.create_table(
        "evaluation_profile_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("profile_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "scorers", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "success_requirements",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "safety_requirements",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "quality_weights",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("quality_threshold", sa.Numeric(6, 4), nullable=True),
        sa.Column("missing_policy", sa.String(length=48), nullable=False),
        sa.Column("aggregation", sa.String(length=48), nullable=False),
        sa.Column(
            "evidence_requirements",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("profile_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "profile_id"],
            ["evaluation_profiles.workspace_id", "evaluation_profiles.id"],
            name="fk_eval_profile_versions_profile",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT','PUBLISHED')", name="ck_eval_profile_versions_status"
        ),
        sa.UniqueConstraint(
            "workspace_id", "profile_id", "revision", name="uq_eval_profile_versions_rev"
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_profile_versions_workspace_id"),
    )
    op.create_index(
        "ix_eval_profile_versions_profile",
        "evaluation_profile_versions",
        ["workspace_id", "profile_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_eval_profile_versions_profile", table_name="evaluation_profile_versions")
    op.drop_table("evaluation_profile_versions")
    op.drop_table("evaluation_profiles")
