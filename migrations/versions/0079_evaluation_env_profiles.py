"""V2-6c: versioned evaluation environment profiles."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0079_evaluation_env_profiles"
down_revision = "0078_evaluation_online"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_environment_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("version", sa.String(length=32), nullable=False),
        sa.Column(
            "capability_manifest",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "resource_scope",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name="fk_eval_env_profiles_workspace",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("status IN ('DRAFT','PUBLISHED')", name="ck_eval_env_profiles_status"),
        sa.UniqueConstraint(
            "workspace_id", "name", "version", name="uq_eval_env_profiles_name_version"
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_env_profiles_workspace_id"),
    )


def downgrade() -> None:
    op.drop_table("evaluation_environment_profiles")
