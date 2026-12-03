"""Persist research_profile on agent runs for worker-mode durability."""

import sqlalchemy as sa
from alembic import op

revision = "0068_agent_run_research_profile"
down_revision = "0067_approval_reconcile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_runs",
        sa.Column("research_profile", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_runs", "research_profile")
