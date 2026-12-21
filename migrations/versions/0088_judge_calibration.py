"""Persist bounded blind calibration sets and drift history on the locked run."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0088_judge_calibration"
down_revision = "0087_run_retention"
branch_labels = None
depends_on = None

TABLE = "evaluation_judge_calibration_runs"
INDEX = "ix_evaluation_judge_calibration_runs_next_check_at"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("review_set", JSONB()))
    op.add_column(TABLE, sa.Column("drift_checks", JSONB()))
    op.add_column(TABLE, sa.Column("next_check_at", sa.DateTime(timezone=True)))
    op.create_index(INDEX, TABLE, ["next_check_at"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    for column in ("next_check_at", "drift_checks", "review_set"):
        op.drop_column(TABLE, column)
