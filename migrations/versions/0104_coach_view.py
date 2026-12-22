"""Keep private Coach views separate from timeline metadata."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0104_coach_view"
down_revision = "0103_coach_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("run_steps", sa.Column("coach_view", JSONB(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("run_steps", "coach_view")
