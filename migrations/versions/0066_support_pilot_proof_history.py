"""Preserve the budget bases of prior support pilot contracts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0066_support_pilot_proof_history"
down_revision = "0065_support_pilot_metered_cost"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "support_pilot_budgets",
        sa.Column(
            "prior_metered_bases", ARRAY(sa.String(256)), server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("support_pilot_budgets", "prior_metered_bases")
