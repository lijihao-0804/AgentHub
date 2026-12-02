"""Allow an isolated support pilot to charge confirmed usage at its fixed rates."""

import sqlalchemy as sa
from alembic import op

revision = "0065_support_pilot_metered_cost"
down_revision = "0064_support_pilot_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("support_pilot_budgets", sa.Column("metered_basis", sa.String(256)))
    op.add_column("support_pilot_budgets", sa.Column("metered_input_rate", sa.Numeric(20, 8)))
    op.add_column("support_pilot_budgets", sa.Column("metered_output_rate", sa.Numeric(20, 8)))
    op.create_check_constraint(
        "ck_support_pilot_metered_rates",
        "support_pilot_budgets",
        "(metered_basis IS NULL AND metered_input_rate IS NULL AND "
        "metered_output_rate IS NULL) OR "
        "(metered_basis IS NOT NULL AND metered_input_rate IS NOT NULL AND "
        "metered_output_rate IS NOT NULL AND metered_input_rate >= 0 AND "
        "metered_output_rate >= 0 AND metered_input_rate <> 'NaN'::numeric AND "
        "metered_output_rate <> 'NaN'::numeric)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_support_pilot_metered_rates", "support_pilot_budgets", type_="check")
    op.drop_column("support_pilot_budgets", "metered_output_rate")
    op.drop_column("support_pilot_budgets", "metered_input_rate")
    op.drop_column("support_pilot_budgets", "metered_basis")
