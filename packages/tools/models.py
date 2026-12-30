"""Workspace customer and ticket records shared with the governed support tools."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy import Uuid as SQLUuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.database import Base

OPEN_TICKET_STATUSES = ("OPEN", "PENDING", "IN_PROGRESS")


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_customers_workspace", ondelete="CASCADE"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_customers_workspace_id"),
        UniqueConstraint("workspace_id", "customer_ref", name="uq_customers_workspace_ref"),
        Index("ix_customers_workspace_ref", "workspace_id", "customer_ref"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    customer_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320))
    is_evaluation_fixture: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint("version > 0", name="ck_tickets_positive_version"),
        ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_tickets_workspace", ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "customer_id"],
            ["customers.workspace_id", "customers.id"],
            name="fk_tickets_customer_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_tickets_workspace_id"),
        UniqueConstraint("workspace_id", "ticket_ref", name="uq_tickets_workspace_ref"),
        UniqueConstraint(
            "workspace_id", "idempotency_key", name="uq_tickets_workspace_idempotency"
        ),
        Index("ix_tickets_customer", "workspace_id", "customer_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    customer_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    ticket_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="OPEN")
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("amount_fen > 0", name="ck_orders_positive_amount"),
        CheckConstraint("version > 0", name="ck_orders_positive_version"),
        CheckConstraint(
            "state IN ('OPEN', 'REFUNDED', 'CANCELLED')",
            name="ck_orders_state",
        ),
        ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_orders_workspace", ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_orders_owner_user", ondelete="RESTRICT"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_orders_workspace_id"),
        UniqueConstraint("workspace_id", "order_ref", name="uq_orders_workspace_ref"),
        Index("ix_orders_workspace_ref", "workspace_id", "order_ref"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    customer_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    owner_user_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    order_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, server_default="CNY")
    state: Mapped[str] = mapped_column(String(32), nullable=False, server_default="OPEN")
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Refund(Base):
    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint("amount_fen > 0", name="ck_refunds_positive_amount"),
        CheckConstraint(
            "status IN ('SUCCEEDED', 'FAILED', 'UNKNOWN_OUTCOME')",
            name="ck_refunds_status",
        ),
        ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_refunds_workspace", ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "order_id"],
            ["orders.workspace_id", "orders.id"],
            name="fk_refunds_order_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_refunds_workspace_id"),
        UniqueConstraint(
            "workspace_id", "idempotency_key", name="uq_refunds_workspace_idempotency"
        ),
        Index("ix_refunds_workspace_order", "workspace_id", "order_id"),
    )

    id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    order_id: Mapped[UUID] = mapped_column(SQLUuid(as_uuid=True), nullable=False)
    run_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    approval_id: Mapped[UUID | None] = mapped_column(SQLUuid(as_uuid=True))
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    canonical_args_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, server_default="CNY")
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="SUCCEEDED")
    receipt_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


__all__ = ["OPEN_TICKET_STATUSES", "Customer", "Order", "Refund", "Ticket"]
