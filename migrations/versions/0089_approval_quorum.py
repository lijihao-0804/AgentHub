"""Freeze approval quorum and track one-shot pending notifications."""

import sqlalchemy as sa
from alembic import op

revision = "0089_approval_quorum"
down_revision = "0088_judge_calibration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("approvals", sa.Column("proposal_round", sa.Integer()))
    op.add_column(
        "approvals",
        sa.Column("required_approvals", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("approvals", sa.Column("first_approved_by", sa.Uuid()))
    op.add_column("approvals", sa.Column("first_approved_at", sa.DateTime(timezone=True)))
    op.add_column("approvals", sa.Column("notification_status", sa.String(16)))
    op.create_foreign_key(
        "fk_approvals_first_voter",
        "approvals",
        "users",
        ["first_approved_by"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_approvals_quorum",
        "approvals",
        """(required_approvals = 1 AND first_approved_by IS NULL) OR
(required_approvals = 2 AND
 (first_approved_by IS NULL OR first_approved_by <> requested_by) AND
 (decision_status <> 'APPROVED' OR
 (first_approved_by IS NOT NULL AND decided_by IS NOT NULL AND
 decided_by <> requested_by AND decided_by <> first_approved_by AND
 decision_source IS NOT DISTINCT FROM 'HUMAN')))""",
    )
    op.create_check_constraint(
        "ck_approvals_vote_time",
        "approvals",
        "(first_approved_by IS NULL) = (first_approved_at IS NULL)",
    )
    op.create_index(
        "ix_approvals_notification",
        "approvals",
        ["workspace_id", "notification_status", "created_at"],
    )


def downgrade() -> None:
    # Never silently turn an outstanding two-person decision into a single vote.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM approvals
                   WHERE required_approvals = 2 AND decision_status = 'PENDING')
        THEN RAISE EXCEPTION 'Resolve pending dual approvals before downgrade';
        END IF;
    END $$""")
    op.drop_index("ix_approvals_notification", table_name="approvals")
    op.drop_constraint("ck_approvals_vote_time", "approvals", type_="check")
    op.drop_constraint("ck_approvals_quorum", "approvals", type_="check")
    op.drop_constraint("fk_approvals_first_voter", "approvals", type_="foreignkey")
    for name in (
        "notification_status",
        "first_approved_at",
        "first_approved_by",
        "required_approvals",
        "proposal_round",
    ):
        op.drop_column("approvals", name)
