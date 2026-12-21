"""Record the first publication time used to filter delayed terminal deliveries."""

import sqlalchemy as sa
from alembic import op

revision = "0095_online_policy_publication"
down_revision = "0094_run_metrics_hourly"
branch_labels = None
depends_on = None

TABLE = "evaluation_online_policies"
CHECK = "ck_eval_online_policy_publication"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    # Historical publication instants were never recorded. Preserve the former cutoff.
    op.execute(
        "UPDATE evaluation_online_policies SET published_at = created_at WHERE status = 'PUBLISHED'"
    )
    op.create_check_constraint(CHECK, TABLE, "(status = 'PUBLISHED') = (published_at IS NOT NULL)")


def downgrade() -> None:
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.drop_column(TABLE, "published_at")
