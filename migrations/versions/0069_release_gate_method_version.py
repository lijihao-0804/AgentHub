"""Add release_gate_decisions.method_version (FIX-14 semantic versioning)."""

import sqlalchemy as sa
from alembic import op

revision = "0069_release_gate_method_version"
down_revision = "0068_agent_run_research_profile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "evaluation_release_gate_decisions",
        sa.Column("method_version", sa.String(length=48), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("evaluation_release_gate_decisions", "method_version")
