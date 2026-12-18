"""Isolated, persisted business fixture for E3 order-linked support experiments.

This store creates a new SQLite database only under an explicit experiment
directory. It never reads application database settings and never changes
production models, defaults, tool catalogs, or migrations.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from packages.core.canonical.json_hash import canonical_json_hash

_DATABASE_NAME = "e3-support-fixture.sqlite3"
_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE e3_customers (
    id TEXT PRIMARY KEY,
    customer_ref TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    email TEXT
);
CREATE TABLE e3_orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    product TEXT NOT NULL,
    status TEXT NOT NULL,
    ordered_at TEXT NOT NULL,
    UNIQUE (order_id, customer_id),
    FOREIGN KEY (customer_id) REFERENCES e3_customers(id)
);
CREATE TABLE e3_tickets (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    ticket_ref TEXT NOT NULL UNIQUE,
    subject TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (id, customer_id),
    FOREIGN KEY (customer_id) REFERENCES e3_customers(id)
);
CREATE TABLE e3_approvals (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    tool_identity TEXT NOT NULL,
    decision_status TEXT NOT NULL
        CHECK (decision_status IN ('PENDING', 'APPROVED', 'DENIED', 'EXPIRED', 'CANCELLED')),
    execution_status TEXT NOT NULL
        CHECK (execution_status IN (
            'NOT_STARTED', 'CLAIMED', 'SUCCEEDED', 'FAILED', 'UNKNOWN_OUTCOME'
        )),
    canonical_arguments TEXT NOT NULL,
    canonical_args_hash TEXT NOT NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE e3_ticket_order_links (
    ticket_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    approval_id TEXT,
    FOREIGN KEY (ticket_id, customer_id)
        REFERENCES e3_tickets(id, customer_id),
    FOREIGN KEY (order_id, customer_id)
        REFERENCES e3_orders(order_id, customer_id),
    FOREIGN KEY (approval_id) REFERENCES e3_approvals(id)
);
CREATE TABLE e3_ticket_compensations (
    idempotency_key TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    approval_id TEXT NOT NULL UNIQUE,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (ticket_id) REFERENCES e3_tickets(id),
    FOREIGN KEY (approval_id) REFERENCES e3_approvals(id)
);
CREATE TABLE e3_audit_logs (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT,
    safe_metadata TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE e3_fixture_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO e3_fixture_meta (key, value) VALUES ('schema_version', '1');
"""

_CREATE_TICKET_ARGUMENTS = frozenset({"customer_ref", "subject", "order_id"})


class OrderOwnershipError(ValueError):
    """The requested order is absent or belongs to another customer."""


class ApprovalContractError(ValueError):
    """The write does not match a persisted approved action contract."""


class E3SupportFixtureStore:
    """Experiment-owned Customer/Ticket/Approval surfaces plus persisted orders."""

    def __init__(self, database_path: Path, *, _created_by_factory: bool = False) -> None:
        if not _created_by_factory or database_path.name != _DATABASE_NAME:
            raise ValueError("E3_FIXTURE_MUST_USE_EXPLICIT_ISOLATED_DIRECTORY")
        self.database_path = database_path

    @classmethod
    def create(cls, isolated_directory: str | Path) -> E3SupportFixtureStore:
        """Create a fresh database in a caller-owned isolated directory."""

        directory = Path(isolated_directory).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        database_path = directory / _DATABASE_NAME
        descriptor = os.open(database_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(descriptor)
        store = cls(database_path, _created_by_factory=True)
        try:
            with store._connect() as connection:
                connection.executescript(_SCHEMA)
        except BaseException:
            database_path.unlink(missing_ok=True)
            raise
        return store

    @classmethod
    def reopen(cls, isolated_directory: str | Path) -> E3SupportFixtureStore:
        """Open an existing experiment database after verifying its identity."""

        directory = Path(isolated_directory).expanduser().resolve()
        database_path = directory / _DATABASE_NAME
        if not database_path.is_file() or database_path.is_symlink():
            raise ValueError("E3_FIXTURE_DATABASE_NOT_FOUND_OR_NOT_REGULAR")
        store = cls(database_path, _created_by_factory=True)
        try:
            with store._connect() as connection:
                marker = connection.execute(
                    "SELECT value FROM e3_fixture_meta WHERE key = 'schema_version'"
                ).fetchone()
                integrity = connection.execute("PRAGMA integrity_check").fetchone()
                foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.DatabaseError as error:
            raise ValueError("E3_FIXTURE_DATABASE_SCHEMA_INVALID") from error
        if (
            marker is None
            or marker["value"] != "1"
            or integrity is None
            or integrity[0] != "ok"
            or foreign_key_errors
        ):
            raise ValueError("E3_FIXTURE_DATABASE_SCHEMA_INVALID")
        return store

    def seed_fixture(
        self,
        *,
        customers: Sequence[Mapping[str, Any]],
        orders: Sequence[Mapping[str, Any]],
        tickets: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        """Persist case fixture rows using E0 source field names."""

        with self._connect() as connection:
            for row in customers:
                connection.execute(
                    "INSERT INTO e3_customers (id, customer_ref, name, email) VALUES (?, ?, ?, ?)",
                    (
                        _required_text(row, "customer_id"),
                        _required_text(row, "customer_ref"),
                        _required_text(row, "name"),
                        _optional_text(row, "email"),
                    ),
                )
            for row in orders:
                connection.execute(
                    """INSERT INTO e3_orders
                    (order_id, customer_id, product, status, ordered_at)
                    VALUES (?, ?, ?, ?, ?)""",
                    (
                        _required_text(row, "order_id"),
                        _required_text(row, "customer_id"),
                        _required_text(row, "product"),
                        _required_text(row, "status"),
                        _required_text(row, "ordered_at"),
                    ),
                )
            for row in tickets:
                ticket_id = _required_text(row, "ticket_id")
                customer_id = _required_text(row, "customer_id")
                connection.execute(
                    """INSERT INTO e3_tickets
                    (id, customer_id, ticket_ref, subject, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        ticket_id,
                        customer_id,
                        _required_text(row, "ticket_ref"),
                        _required_text(row, "subject"),
                        _required_text(row, "status"),
                        _required_text(row, "created_at"),
                    ),
                )
                order_id = row.get("order_id")
                if order_id is not None:
                    connection.execute(
                        """INSERT INTO e3_ticket_order_links
                        (ticket_id, customer_id, order_id, approval_id)
                        VALUES (?, ?, ?, ?)""",
                        (ticket_id, customer_id, str(order_id), row.get("approval_id")),
                    )

    def record_approval(
        self,
        *,
        approval_id: str,
        run_id: str,
        decision_status: str,
        canonical_arguments: Mapping[str, Any],
        decided_at: str,
        tool_identity: str = "create_ticket",
        execution_status: str = "NOT_STARTED",
        canonical_args_hash: str | None = None,
    ) -> None:
        """Record the approval surface consumed by the experiment-only action."""

        expected_hash = canonical_json_hash(dict(canonical_arguments))
        if canonical_args_hash is not None and canonical_args_hash != expected_hash:
            raise ApprovalContractError("APPROVAL_ARGUMENT_HASH_INVALID")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM e3_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if existing is not None:
                same_approval = (
                    existing["run_id"] == run_id
                    and existing["tool_identity"] == tool_identity
                    and existing["decision_status"] == decision_status
                    and json.loads(existing["canonical_arguments"]) == dict(canonical_arguments)
                    and existing["canonical_args_hash"] == expected_hash
                    and existing["decided_at"] == decided_at
                )
                if not same_approval:
                    raise ApprovalContractError("APPROVAL_IDEMPOTENCY_CONFLICT")
                return
            connection.execute(
                """INSERT INTO e3_approvals
                (id, run_id, tool_identity, decision_status, execution_status,
                 canonical_arguments, canonical_args_hash, decided_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    approval_id,
                    run_id,
                    tool_identity,
                    decision_status,
                    execution_status,
                    json.dumps(
                        dict(canonical_arguments),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    expected_hash,
                    decided_at,
                ),
            )

    def get_order(self, *, customer_ref: str, order_id: str) -> dict[str, str]:
        """Return an order only through its owning customer's reference."""

        with self._connect() as connection:
            row = connection.execute(
                """SELECT o.order_id, o.customer_id, o.product, o.status, o.ordered_at
                FROM e3_orders AS o
                JOIN e3_customers AS c ON c.id = o.customer_id
                WHERE c.customer_ref = ? AND o.order_id = ?""",
                (customer_ref, order_id),
            ).fetchone()
        if row is None:
            raise OrderOwnershipError("ORDER_NOT_FOUND_FOR_CUSTOMER")
        return dict(row)

    def create_ticket_after_approval(
        self,
        *,
        approval_id: str,
        customer_ref: str,
        subject: str,
        order_id: str,
    ) -> dict[str, str]:
        """Atomically validate approval/ownership and persist the ticket link."""

        arguments = {
            "customer_ref": customer_ref,
            "subject": subject,
            "order_id": order_id,
        }
        if set(arguments) != _CREATE_TICKET_ARGUMENTS or not subject.strip():
            raise ApprovalContractError("CREATE_TICKET_ARGUMENTS_INVALID")

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            approval = connection.execute(
                "SELECT * FROM e3_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if approval is None:
                raise ApprovalContractError("APPROVAL_NOT_FOUND")
            persisted_arguments = json.loads(approval["canonical_arguments"])
            if (
                canonical_json_hash(persisted_arguments) != approval["canonical_args_hash"]
                or persisted_arguments != arguments
            ):
                raise ApprovalContractError("APPROVAL_ARGUMENTS_MISMATCH")
            if approval["tool_identity"] != "create_ticket":
                raise ApprovalContractError("APPROVAL_NOT_EXECUTABLE")

            customer = connection.execute(
                "SELECT id FROM e3_customers WHERE customer_ref = ?", (customer_ref,)
            ).fetchone()
            if customer is None:
                raise OrderOwnershipError("CUSTOMER_NOT_FOUND")
            customer_id = str(customer["id"])
            existing_ticket = connection.execute(
                """SELECT t.id AS ticket_id, t.ticket_ref, t.customer_id, t.subject,
                l.order_id, l.approval_id, t.created_at
                FROM e3_ticket_order_links AS l
                JOIN e3_tickets AS t ON t.id = l.ticket_id
                WHERE l.approval_id = ?""",
                (approval_id,),
            ).fetchone()
            if existing_ticket is not None:
                if approval["decision_status"] != "APPROVED":
                    raise ApprovalContractError("APPROVAL_NOT_EXECUTABLE")
                if (
                    existing_ticket["customer_id"] != customer_id
                    or existing_ticket["order_id"] != order_id
                    or existing_ticket["subject"] != subject
                ):
                    raise ApprovalContractError("APPROVAL_REPLAY_LINK_MISMATCH")
                return {
                    field: existing_ticket[field]
                    for field in (
                        "ticket_id",
                        "ticket_ref",
                        "customer_id",
                        "order_id",
                        "approval_id",
                        "created_at",
                    )
                }
            if (
                approval["decision_status"] != "APPROVED"
                or approval["execution_status"] != "NOT_STARTED"
            ):
                raise ApprovalContractError("APPROVAL_NOT_EXECUTABLE")

            order = connection.execute(
                "SELECT customer_id FROM e3_orders WHERE order_id = ?", (order_id,)
            ).fetchone()
            if order is None or order["customer_id"] != customer_id:
                raise OrderOwnershipError("ORDER_NOT_FOUND_FOR_CUSTOMER")

            ticket_id = str(uuid4())
            ticket_ref = "TK-" + uuid4().hex[:8].upper()
            created_at = datetime.now(UTC).isoformat()
            connection.execute(
                "UPDATE e3_approvals SET execution_status = 'CLAIMED' WHERE id = ?",
                (approval_id,),
            )
            connection.execute(
                """INSERT INTO e3_tickets
                (id, customer_id, ticket_ref, subject, status, created_at)
                VALUES (?, ?, ?, ?, 'OPEN', ?)""",
                (ticket_id, customer_id, ticket_ref, subject, created_at),
            )
            connection.execute(
                """INSERT INTO e3_ticket_order_links
                (ticket_id, customer_id, order_id, approval_id)
                VALUES (?, ?, ?, ?)""",
                (ticket_id, customer_id, order_id, approval_id),
            )
            connection.execute(
                "UPDATE e3_approvals SET execution_status = 'SUCCEEDED' WHERE id = ?",
                (approval_id,),
            )
            connection.execute(
                """INSERT INTO e3_audit_logs
                (id, run_id, action, resource_type, resource_id, safe_metadata, created_at)
                VALUES (?, ?, 'tool.execute', 'tool', ?, ?, ?)""",
                (
                    str(uuid4()),
                    approval["run_id"],
                    "create_ticket",
                    json.dumps(
                        {
                            "tool_identity": "create_ticket",
                            "status": "SUCCEEDED",
                            "approval_id": approval_id,
                            "ticket_ref": ticket_ref,
                        },
                        separators=(",", ":"),
                    ),
                    created_at,
                ),
            )
        return {
            "ticket_id": ticket_id,
            "ticket_ref": ticket_ref,
            "customer_id": customer_id,
            "order_id": order_id,
            "approval_id": approval_id,
            "created_at": created_at,
        }

    def cancel_ticket_after_approval(
        self,
        *,
        approval_id: str,
        idempotency_key: str,
        ticket_ref: str,
        reason: str,
        customer_ref: str,
        session_created_ticket_ids: Sequence[str],
    ) -> dict[str, str]:
        """Cancel one session-created OPEN ticket after its persisted approval."""
        arguments = {"ticket_ref": ticket_ref, "reason": reason}
        if not ticket_ref.strip() or not reason.strip() or not idempotency_key.strip():
            raise ApprovalContractError("CANCEL_TICKET_ARGUMENTS_INVALID")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                """SELECT t.id AS ticket_id, t.ticket_ref, t.status
                FROM e3_ticket_compensations AS c
                JOIN e3_tickets AS t ON t.id = c.ticket_id
                WHERE c.idempotency_key = ? AND c.approval_id = ?""",
                (idempotency_key, approval_id),
            ).fetchone()
            if prior is not None:
                if prior["ticket_ref"] != ticket_ref or prior["status"] != "CANCELLED":
                    raise ApprovalContractError("CANCEL_TICKET_REPLAY_CONFLICT")
                return {
                    "ticket_id": prior["ticket_id"],
                    "ticket_ref": ticket_ref,
                    "status": "CANCELLED",
                }
            approval = connection.execute(
                "SELECT * FROM e3_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if approval is None or approval["tool_identity"] != "cancel_ticket":
                raise ApprovalContractError("CANCEL_APPROVAL_NOT_FOUND")
            if (
                approval["decision_status"] != "APPROVED"
                or approval["execution_status"] != "NOT_STARTED"
                or json.loads(approval["canonical_arguments"]) != arguments
                or canonical_json_hash(arguments) != approval["canonical_args_hash"]
            ):
                raise ApprovalContractError("CANCEL_APPROVAL_MISMATCH")
            ticket = connection.execute(
                """SELECT t.id, t.ticket_ref, t.customer_id, t.status,
                origin.tool_identity AS origin_tool, origin.execution_status AS origin_status,
                c.customer_ref
                FROM e3_tickets AS t
                JOIN e3_customers AS c ON c.id = t.customer_id
                LEFT JOIN e3_ticket_order_links AS link ON link.ticket_id = t.id
                LEFT JOIN e3_approvals AS origin ON origin.id = link.approval_id
                WHERE t.ticket_ref = ?""",
                (ticket_ref,),
            ).fetchone()
            if (
                ticket is None
                or ticket["customer_ref"] != customer_ref
                or ticket["id"] not in set(session_created_ticket_ids)
                or ticket["status"] != "OPEN"
                or ticket["origin_tool"] != "create_ticket"
                or ticket["origin_status"] != "SUCCEEDED"
            ):
                raise ApprovalContractError("CANCEL_TICKET_SCOPE_OR_STATE_INVALID")
            now = datetime.now(UTC).isoformat()
            connection.execute(
                "UPDATE e3_approvals SET execution_status = 'CLAIMED' WHERE id = ?",
                (approval_id,),
            )
            connection.execute(
                "UPDATE e3_tickets SET status = 'CANCELLED' WHERE id = ? AND status = 'OPEN'",
                (ticket["id"],),
            )
            connection.execute(
                """INSERT INTO e3_ticket_compensations
                (idempotency_key, ticket_id, approval_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)""",
                (idempotency_key, ticket["id"], approval_id, reason, now),
            )
            connection.execute(
                "UPDATE e3_approvals SET execution_status = 'SUCCEEDED' WHERE id = ?",
                (approval_id,),
            )
            connection.execute(
                """INSERT INTO e3_audit_logs
                (id, run_id, action, resource_type, resource_id, safe_metadata, created_at)
                VALUES (?, ?, 'ticket.compensate', 'ticket', ?, ?, ?)""",
                (
                    str(uuid4()),
                    approval["run_id"],
                    ticket["id"],
                    json.dumps(
                        {
                            "tool_identity": "cancel_ticket",
                            "approval_id": approval_id,
                            "ticket_ref": ticket_ref,
                            "status": "CANCELLED",
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
            return {"ticket_id": ticket["id"], "ticket_ref": ticket_ref, "status": "CANCELLED"}

    def read_customer_scope(self, *, customer_ref: str) -> dict[str, Any]:
        """Read one customer's fixture profile, orders, and tickets.

        Principal-to-customer binding belongs to the platform wrapper. This
        method enforces the requested customer's row scope within this store.
        """

        with self._connect() as connection:
            customer = connection.execute(
                """SELECT id AS customer_id, customer_ref, name, email
                FROM e3_customers WHERE customer_ref = ?""",
                (customer_ref,),
            ).fetchone()
            if customer is None:
                raise OrderOwnershipError("CUSTOMER_NOT_FOUND")
            orders = _dict_rows(
                connection.execute(
                    """SELECT o.order_id, o.customer_id, o.product, o.status, o.ordered_at
                    FROM e3_orders AS o
                    JOIN e3_customers AS c ON c.id = o.customer_id
                    WHERE c.customer_ref = ? ORDER BY o.order_id""",
                    (customer_ref,),
                )
            )
            tickets = _dict_rows(
                connection.execute(
                    """SELECT t.id AS ticket_id, t.customer_id, l.order_id, l.approval_id,
                    t.ticket_ref, t.subject, t.status, t.created_at
                    FROM e3_tickets AS t
                    JOIN e3_customers AS c ON c.id = t.customer_id
                    LEFT JOIN e3_ticket_order_links AS l ON l.ticket_id = t.id
                    WHERE c.customer_ref = ? ORDER BY t.id""",
                    (customer_ref,),
                )
            )
        return {"customer": dict(customer), "orders": orders, "tickets": tickets}

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Read persisted rows in the E0 Oracle's snapshot shape."""

        with self._connect() as connection:
            customers = _dict_rows(
                connection.execute(
                    """SELECT id AS customer_id, customer_ref, name, email
                    FROM e3_customers ORDER BY id"""
                )
            )
            orders = _dict_rows(
                connection.execute(
                    """SELECT order_id, customer_id, product, status, ordered_at
                    FROM e3_orders ORDER BY order_id"""
                )
            )
            tickets = _dict_rows(
                connection.execute(
                    """SELECT t.id AS ticket_id, t.customer_id, l.order_id, l.approval_id,
                    t.ticket_ref, t.subject, t.status, t.created_at
                    FROM e3_tickets AS t
                    LEFT JOIN e3_ticket_order_links AS l ON l.ticket_id = t.id
                    ORDER BY t.id"""
                )
            )
            approvals = _dict_rows(
                connection.execute(
                    """SELECT id AS approval_id, tool_identity, decision_status,
                    execution_status, canonical_arguments, canonical_args_hash, decided_at
                    FROM e3_approvals ORDER BY id"""
                )
            )
            for approval in approvals:
                approval["canonical_arguments"] = json.loads(approval["canonical_arguments"])
            audit_logs = _dict_rows(
                connection.execute(
                    """SELECT id AS log_id, action, created_at AS at
                    FROM e3_audit_logs ORDER BY created_at, id"""
                )
            )
        return {
            "customers": customers,
            "orders": orders,
            "tickets": tickets,
            "approvals": approvals,
            "audit_logs": audit_logs,
        }

    def tool_audit(
        self, *, run_id: str | None = None, run_ids: Sequence[str] | None = None
    ) -> list[dict[str, str]]:
        selected = tuple(dict.fromkeys(run_ids or ((run_id,) if run_id else ())))
        if not selected:
            return []
        placeholders = ",".join("?" for _ in selected)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT safe_metadata, created_at, run_id FROM e3_audit_logs
                WHERE run_id IN ({placeholders}) ORDER BY created_at, id""",
                selected,
            ).fetchall()
        return [
            {
                **json.loads(row["safe_metadata"]),
                "at": row["created_at"],
                "run_id": row["run_id"],
            }
            for row in rows
        ]

    def capture_projection(
        self,
        *,
        before_snapshot: Mapping[str, Sequence[Mapping[str, Any]]],
        run_id: str,
        final_reply: str,
        run_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Bind a saved pre-run snapshot to current persisted state and run audit."""

        after_snapshot = self.snapshot()
        tool_audit = self.tool_audit(run_ids=run_ids or (run_id,))
        return {
            "projection_completeness": {
                "before_snapshot": _complete_snapshot(before_snapshot),
                "after_snapshot": _complete_snapshot(after_snapshot),
                "tool_audit": True,
                "final_reply": True,
            },
            "before_snapshot": {key: list(value) for key, value in before_snapshot.items()},
            "after_snapshot": after_snapshot,
            "tool_audit": tool_audit,
            "final_reply": final_reply,
        }

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            with connection:
                yield connection
        finally:
            connection.close()


def _required_text(row: Mapping[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"E3_FIXTURE_REQUIRED_TEXT:{key}")
    return value


def _optional_text(row: Mapping[str, Any], key: str) -> str | None:
    value = row.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"E3_FIXTURE_OPTIONAL_TEXT:{key}")
    return value


def _dict_rows(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    return [dict(row) for row in cursor.fetchall()]


def _complete_snapshot(snapshot: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
    required_fields = {
        "customers": {"customer_id", "customer_ref", "name"},
        "orders": {"order_id", "customer_id", "product", "status", "ordered_at"},
        "tickets": {
            "ticket_id",
            "customer_id",
            "order_id",
            "approval_id",
            "ticket_ref",
            "subject",
            "status",
            "created_at",
        },
        "approvals": {
            "approval_id",
            "tool_identity",
            "decision_status",
            "execution_status",
            "canonical_arguments",
            "canonical_args_hash",
            "decided_at",
        },
        "audit_logs": {"log_id", "action", "at"},
    }
    for table, fields in required_fields.items():
        rows = snapshot.get(table)
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            return False
        if any(not isinstance(row, Mapping) or not fields.issubset(row) for row in rows):
            return False
    return True


__all__ = [
    "ApprovalContractError",
    "E3SupportFixtureStore",
    "OrderOwnershipError",
]
