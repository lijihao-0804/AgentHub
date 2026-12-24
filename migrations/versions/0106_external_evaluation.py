"""Bind external trials to the existing tenant-scoped experiment and case ledger."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0106_external_evaluation"
down_revision = "0105_voice_turns"
branch_labels = None
depends_on = None

TABLE = "evaluation_experiment_runs"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("external_request_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("external_execution", postgresql.JSONB(), nullable=True))
    op.create_unique_constraint(
        "uq_eval_external_request", TABLE, ["workspace_id", "external_request_id"]
    )
    op.create_check_constraint(
        "ck_eval_external_plan_pair",
        TABLE,
        "(external_request_id IS NULL) = (external_execution IS NULL)",
    )


def downgrade() -> None:
    # Older workers must never mistake an external trial for an ordinary queued job.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM evaluation_experiment_runs WHERE external_request_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Retain external experiment provenance before downgrading';
        END IF;
    END $$""")
    op.drop_constraint("ck_eval_external_plan_pair", TABLE, type_="check")
    op.drop_constraint("uq_eval_external_request", TABLE, type_="unique")
    op.drop_column(TABLE, "external_execution")
    op.drop_column(TABLE, "external_request_id")
