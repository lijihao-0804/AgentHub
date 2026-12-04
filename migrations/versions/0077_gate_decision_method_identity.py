"""V2-5b: allow multiple gate decisions per comparison/policy by method version (REGATE)."""

from alembic import op

revision = "0077_gate_decision_method"
down_revision = "0076_evaluation_holdout_budgets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        "uq_evaluation_gate_decisions_identity",
        "evaluation_release_gate_decisions",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_evaluation_gate_decisions_identity",
        "evaluation_release_gate_decisions",
        ["workspace_id", "comparison_id", "policy_id", "method_version"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_evaluation_gate_decisions_identity",
        "evaluation_release_gate_decisions",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_evaluation_gate_decisions_identity",
        "evaluation_release_gate_decisions",
        ["workspace_id", "comparison_id", "policy_id"],
    )
