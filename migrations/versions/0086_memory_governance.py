"""Optional scope metadata for long-term memory."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0086_memory_governance"
down_revision = "0085_mcp_write_strategy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspace_memories", sa.Column("condition", sa.String(200), nullable=True))
    op.add_column(
        "workspace_memories", sa.Column("scope_tags", JSONB(none_as_null=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("workspace_memories", "scope_tags")
    op.drop_column("workspace_memories", "condition")
