"""Record the single irreversible dispatch separately from the approval claim."""

import sqlalchemy as sa
from alembic import op

revision = "0099_approval_dispatch"
down_revision = "0098_eval_run_blind_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "approvals", sa.Column("dispatch_started_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("approvals", "dispatch_started_at")
