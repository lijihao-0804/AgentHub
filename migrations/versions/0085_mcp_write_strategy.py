"""Opt-in MCP write header and receipt revision bindings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0085_mcp_write_strategy"
down_revision = "0084_eval_gate_partial_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "mcp_connections", sa.Column("write_strategy", JSONB(), nullable=False, server_default="{}")
    )


def downgrade() -> None:
    op.drop_column("mcp_connections", "write_strategy")
