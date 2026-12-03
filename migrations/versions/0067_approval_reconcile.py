"""Add manual-reconciliation terminal states to approval execution status.

UNKNOWN_OUTCOME can now be closed by a human, without re-dispatching the external
write, as CONFIRMED_SUCCEEDED or CONFIRMED_NOT_EXECUTED.
"""

from alembic import op

revision = "0067_approval_reconcile"
down_revision = "0066_support_pilot_proof_history"
branch_labels = None
depends_on = None

_OLD = (
    "execution_status IN ('NOT_STARTED', 'CLAIMED', 'SUCCEEDED', 'FAILED', "
    "'UNKNOWN_OUTCOME')"
)
_NEW = (
    "execution_status IN ('NOT_STARTED', 'CLAIMED', 'SUCCEEDED', 'FAILED', "
    "'UNKNOWN_OUTCOME', 'CONFIRMED_SUCCEEDED', 'CONFIRMED_NOT_EXECUTED')"
)


def upgrade() -> None:
    op.drop_constraint("ck_approvals_execution_status", "approvals", type_="check")
    op.create_check_constraint("ck_approvals_execution_status", "approvals", _NEW)


def downgrade() -> None:
    op.drop_constraint("ck_approvals_execution_status", "approvals", type_="check")
    op.create_check_constraint("ck_approvals_execution_status", "approvals", _OLD)
