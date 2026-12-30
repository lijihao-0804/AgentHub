"""Add workspace-scoped orders and refunds tables for governed refund actions."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0113_support_orders_refunds"
down_revision = "0112_knowledge_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=True),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("order_ref", sa.String(length=128), nullable=False),
        sa.Column("amount_fen", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="CNY"),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="OPEN"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("amount_fen > 0", name="ck_orders_positive_amount"),
        sa.CheckConstraint("version > 0", name="ck_orders_positive_version"),
        sa.CheckConstraint(
            "state IN ('OPEN', 'REFUNDED', 'CANCELLED')",
            name="ck_orders_state",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_orders_workspace", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_orders_owner_user", ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "id", name="uq_orders_workspace_id"),
        sa.UniqueConstraint("workspace_id", "order_ref", name="uq_orders_workspace_ref"),
    )
    op.create_index("ix_orders_workspace_ref", "orders", ["workspace_id", "order_ref"])

    op.create_table(
        "refunds",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("approval_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("canonical_args_hash", sa.String(length=64), nullable=False),
        sa.Column("amount_fen", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="CNY"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="SUCCEEDED"),
        sa.Column("receipt_ref", sa.String(length=128), nullable=False),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("amount_fen > 0", name="ck_refunds_positive_amount"),
        sa.CheckConstraint(
            "status IN ('SUCCEEDED', 'FAILED', 'UNKNOWN_OUTCOME')",
            name="ck_refunds_status",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_refunds_workspace", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "order_id"],
            ["orders.workspace_id", "orders.id"],
            name="fk_refunds_order_workspace",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "id", name="uq_refunds_workspace_id"),
        sa.UniqueConstraint(
            "workspace_id", "idempotency_key", name="uq_refunds_workspace_idempotency"
        ),
    )
    op.create_index("ix_refunds_workspace_order", "refunds", ["workspace_id", "order_id"])


def downgrade() -> None:
    op.drop_index("ix_refunds_workspace_order", table_name="refunds")
    op.drop_table("refunds")
    op.drop_index("ix_orders_workspace_ref", table_name="orders")
    op.drop_table("orders")
