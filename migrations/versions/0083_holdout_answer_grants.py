"""Grant HOLDOUT answer access per dataset.

Revision ID: 0083_holdout_answer_grants
Revises: 0082_workspace_governance
"""

import sqlalchemy as sa
from alembic import op

revision = "0083_holdout_answer_grants"
down_revision = "0082_workspace_governance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_holdout_answer_grants",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("dataset_id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "dataset_id"],
            ["evaluation_datasets.workspace_id", "evaluation_datasets.id"],
            name="fk_holdout_answer_grant_dataset",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "user_id"],
            ["workspace_memberships.workspace_id", "workspace_memberships.user_id"],
            name="fk_holdout_answer_grant_workspace_member",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_holdout_answer_grant_member",
        "evaluation_holdout_answer_grants",
        ["workspace_id", "user_id"],
    )


def downgrade() -> None:
    op.drop_table("evaluation_holdout_answer_grants")
