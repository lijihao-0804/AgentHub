"""Index evaluation case origins for ordinary and evaluation Run lookups."""

import sqlalchemy as sa
from alembic import op

revision = "0097_eval_case_agent_run"
down_revision = "0096_metrics_update_guard"
branch_labels = None
depends_on = None

TABLE = "evaluation_experiment_case_results"
INDEX = "ix_evaluation_case_results_workspace_agent_run"


def upgrade() -> None:
    op.create_index(
        INDEX,
        TABLE,
        ["workspace_id", "agent_run_id"],
        postgresql_where=sa.text("agent_run_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
