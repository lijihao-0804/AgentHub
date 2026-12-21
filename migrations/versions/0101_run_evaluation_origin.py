"""Remember isolated runs before a driver can attach its binding and case."""

import sqlalchemy as sa
from alembic import op

revision = "0101_run_evaluation_origin"
down_revision = "0100_run_physical_reads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # False means no creation-time marker. Historical links and PREPARE
    # evidence are still checked independently by the policy adapter.
    op.add_column(
        "agent_runs",
        sa.Column("is_evaluation", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("agent_runs", "is_evaluation")
