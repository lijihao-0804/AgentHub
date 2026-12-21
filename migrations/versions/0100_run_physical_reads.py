"""Persist read dispatch reservations independently of graph proposal counts."""

import sqlalchemy as sa
from alembic import op

revision = "0100_run_physical_reads"
down_revision = "0099_approval_dispatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_runs",
        sa.Column("physical_read_count", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("agent_runs", "physical_read_count")
