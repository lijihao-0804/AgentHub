"""V2-1g single-use evaluation dispatch permits."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0071_evaluation_dispatch_permits"
down_revision = "0070_evaluation_execution_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_dispatch_permits",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_binding_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("decision_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("permit_hash", sa.String(length=64), nullable=False),
        sa.Column("lease_fence", sa.BigInteger(), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "run_binding_id"],
            ["evaluation_run_bindings.workspace_id", "evaluation_run_bindings.id"],
            name="fk_eval_dispatch_permits_binding",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "decision_id"],
            ["evaluation_dispatch_decisions.workspace_id", "evaluation_dispatch_decisions.id"],
            name="fk_eval_dispatch_permits_decision",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_eval_dispatch_permits_workspace_id"),
        sa.UniqueConstraint("workspace_id", "permit_hash", name="uq_eval_dispatch_permits_hash"),
    )
    op.create_index(
        "ix_eval_dispatch_permits_binding",
        "evaluation_dispatch_permits",
        ["workspace_id", "run_binding_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_eval_dispatch_permits_binding", table_name="evaluation_dispatch_permits"
    )
    op.drop_table("evaluation_dispatch_permits")
