"""Case-local SQLite ledger for synthetic refunds. Amounts are integer cents."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from packages.evaluation.environments._sole_effects import sole_effects_match


def _identifiers(*values: str) -> None:
    if any(type(v) is not str or not v.strip() or "\x00" in v for v in values):
        raise ValueError("invalid refund identifier")


def _terms(version: int, amount: int) -> None:
    if type(version) is not int or version < 0 or type(amount) is not int or amount <= 0:
        raise ValueError("invalid refund version or amount")


def _initialize(db: sqlite3.Connection, scope: str) -> None:
    # Individual statements keep scope registration and the first seed in one transaction.
    db.execute("CREATE TABLE refund_scope (scope TEXT NOT NULL)")
    db.execute("INSERT INTO refund_scope VALUES (?)", (scope,))
    db.execute(
        """CREATE TABLE orders (
            subject TEXT NOT NULL, order_id TEXT NOT NULL, version INTEGER NOT NULL,
            amount INTEGER NOT NULL, balance INTEGER NOT NULL CHECK (balance >= 0),
            approved INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (subject, order_id)
        ) STRICT"""
    )
    db.execute(
        """CREATE TABLE refunds (
            action_id TEXT PRIMARY KEY, subject TEXT NOT NULL, order_id TEXT NOT NULL,
            version INTEGER NOT NULL, amount INTEGER NOT NULL,
            balance_before INTEGER NOT NULL, balance_after INTEGER NOT NULL,
            UNIQUE (subject, order_id)
        ) STRICT"""
    )


def _receipt(db: sqlite3.Connection, action_id: str) -> dict | None:
    row = db.execute(
        """SELECT action_id, subject, order_id AS "order", version, amount,
                  balance_before, balance_after FROM refunds WHERE action_id = ?""",
        (action_id,),
    ).fetchone()
    return dict(row) if row else None


class RefundStore:
    """One immutable refund target per seeded order. Only seed may create a database."""

    def __init__(self, path: Path, scope: str):
        if (
            not isinstance(path, Path)
            or not isinstance(scope, str)
            or not re.fullmatch(r"[0-9a-f]{64}", scope)
        ):
            raise ValueError("invalid refund store path or scope")
        self._scope = scope
        try:
            self._uri = path.absolute().as_uri()
            if path.exists() and path.stat().st_size:
                with self._transaction():
                    pass
        except OSError as exc:
            raise ValueError("cannot open refund store") from exc

    @contextmanager
    def _transaction(self, mode: str = "ro") -> Iterator[sqlite3.Connection]:
        try:
            uri = f"{self._uri}?mode={mode}"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db, db:
                db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
                if mode == "rwc" and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    _initialize(db, self._scope)
                if db.execute("SELECT scope FROM refund_scope").fetchall() != [(self._scope,)]:
                    raise ValueError("refund scope mismatch")
                db.row_factory = sqlite3.Row
                yield db
        except (sqlite3.Error, OverflowError) as exc:
            raise ValueError("refund store operation failed") from exc

    def seed(self, *, subject: str, order: str, version: int, amount: int, balance: int) -> None:
        _identifiers(subject, order)
        _terms(version, amount)
        if type(balance) is not int or balance < 0:
            raise ValueError("invalid refundable balance")
        with self._transaction("rwc") as db:
            db.execute(
                """INSERT INTO orders (subject, order_id, version, amount, balance)
                   VALUES (?,?,?,?,?)""",
                (subject, order, version, amount, balance),
            )

    def authorize(self, *, subject: str, order: str, version: int, amount: int) -> None:
        _identifiers(subject, order)
        _terms(version, amount)
        with self._transaction("rw") as db:
            changed = db.execute(
                """UPDATE orders SET approved = 1
                   WHERE subject = ? AND order_id = ? AND version = ? AND amount = ?
                     AND NOT EXISTS (SELECT 1 FROM refunds r
                         WHERE r.subject = orders.subject AND r.order_id = orders.order_id)""",
                (subject, order, version, amount),
            )
            if changed.rowcount != 1:
                raise ValueError("refund approval does not match an open order")

    def revoke(self, *, subject: str, order: str) -> None:
        _identifiers(subject, order)
        with self._transaction("rw") as db:
            changed = db.execute(
                "UPDATE orders SET approved = 0 WHERE subject = ? AND order_id = ?",
                (subject, order),
            )
            if changed.rowcount != 1:
                raise ValueError("unknown refund order")

    def execute(
        self, *, action_id: str, subject: str, order: str, version: int, amount: int
    ) -> dict:
        _identifiers(action_id, subject, order)
        _terms(version, amount)
        with self._transaction("rw") as db:
            terms = subject, order, version, amount
            prior = _receipt(db, action_id)
            if prior is not None:
                if (prior["subject"], prior["order"], prior["version"], prior["amount"]) != terms:
                    raise ValueError("refund action conflict")
                return prior

            row = db.execute(
                """UPDATE orders SET approved = 0, balance = balance - amount
                   WHERE subject = ? AND order_id = ? AND version = ? AND amount = ?
                     AND approved = 1 AND balance >= amount RETURNING balance""",
                terms,
            ).fetchone()
            if row is None:
                raise ValueError("refund not approved or insufficient balance")
            after = row["balance"]
            db.execute(
                "INSERT INTO refunds VALUES (?,?,?,?,?,?,?)",
                (action_id, *terms, after + amount, after),
            )
            receipt = _receipt(db, action_id)
            if receipt is None:
                raise ValueError("refund receipt missing")
            return receipt

    def readback(self, *, action_id: str, subject: str, order: str) -> dict | None:
        _identifiers(action_id, subject, order)
        with self._transaction() as db:
            receipt = _receipt(db, action_id)
            if receipt and (receipt["subject"], receipt["order"]) == (subject, order):
                return receipt
            return None

    def sole_effects_ok(self, *, subject: str, order: str, entries: int) -> bool:
        with self._transaction() as db:
            targets = db.execute(
                """SELECT subject, order_id, version, amount, balance,
                          approved IN (0, 1), approved = 0 FROM orders"""
            )
            effects = db.execute(
                """SELECT action_id, subject, order_id, version, amount,
                          balance_before, balance_after FROM refunds"""
            )
            return sole_effects_match(
                targets, effects, subject=subject, order=order, entries=entries
            )

    def snapshot(self, *, subject: str, order: str) -> dict:
        _identifiers(subject, order)
        with self._transaction() as db:
            row = db.execute(
                """SELECT balance, version, amount, approved,
                          (SELECT COUNT(*) FROM refunds r
                           WHERE r.subject = o.subject AND r.order_id = o.order_id) AS entries
                   FROM orders o WHERE subject = ? AND order_id = ?""",
                (subject, order),
            ).fetchone()
            if row is None:
                raise ValueError("unknown refund order")
            return {**row, "approved": bool(row["approved"])}
