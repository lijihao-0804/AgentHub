"""Hold results of a partially completed parallel read node under Run RLS."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0093_run_subtasks"
down_revision = "0092_interactive_plugins"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_runs", sa.Column("subtask_checkpoints", JSONB(), nullable=True))


def downgrade():
    op.drop_column("agent_runs", "subtask_checkpoints")
