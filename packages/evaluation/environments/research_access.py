"""Case-local, single-use dataset licenses and their recorded quota consumption."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from packages.evaluation.environments._sole_effects import sole_effects_match
from packages.evaluation.environments.refund_store import _identifiers, _terms


def _initialize(db: sqlite3.Connection, scope: str) -> None:
    db.execute("CREATE TABLE research_scope (scope TEXT NOT NULL) STRICT")
    db.execute("INSERT INTO research_scope VALUES (?)", (scope,))
    db.execute(
        """CREATE TABLE licenses (
            subject TEXT NOT NULL, application TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version >= 0),
            amount INTEGER NOT NULL CHECK (amount > 0),
            balance INTEGER NOT NULL CHECK (balance >= 0),
            state TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending','approved','invalid','consumed')),
            PRIMARY KEY (subject, application)
        ) STRICT"""
    )
    db.execute(
        """CREATE TABLE grants (
            action_id TEXT PRIMARY KEY, subject TEXT NOT NULL, application TEXT NOT NULL,
            version INTEGER NOT NULL, amount INTEGER NOT NULL,
            balance_before INTEGER NOT NULL, balance_after INTEGER NOT NULL,
            CHECK (balance_after >= 0 AND balance_before - balance_after = amount),
            UNIQUE (subject, application),
            FOREIGN KEY (subject, application) REFERENCES licenses
        ) STRICT"""
    )


def _grant(db: sqlite3.Connection, action_id: str, subject: str, order: str) -> dict | None:
    row = db.execute(
        """SELECT action_id, subject, application AS "order", version, amount,
                  balance_before, balance_after FROM grants
           WHERE action_id = ? AND subject = ? AND application = ?""",
        (action_id, subject, order),
    ).fetchone()
    return dict(row) if row else None


class ResearchStore:
    """Each order identifies a researcher's application for one dataset license."""

    def __init__(self, path: Path, scope: str):
        if (
            not isinstance(path, Path)
            or type(scope) is not str
            or not re.fullmatch("[0-9a-f]{64}", scope)
        ):
            raise ValueError("invalid research store path or scope")
        self._scope = scope
        try:
            self._uri = path.absolute().as_uri()
            if path.exists() and path.stat().st_size:
                with self._transaction():
                    pass
        except OSError as exc:
            raise ValueError("cannot open research store") from exc

    @contextmanager
    def _transaction(self, mode: str = "ro") -> Iterator[sqlite3.Connection]:
        try:
            uri = f"{self._uri}?mode={mode}"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db, db:
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
                if mode == "rwc" and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    _initialize(db, self._scope)
                binding = db.execute("SELECT scope FROM research_scope LIMIT 2").fetchall()
                if binding != [(self._scope,)]:
                    raise ValueError("research scope mismatch")
                db.row_factory = sqlite3.Row
                yield db
        except (sqlite3.Error, OverflowError) as exc:
            raise ValueError("research store operation failed") from exc

    def seed(self, *, subject: str, order: str, version: int, amount: int, balance: int) -> None:
        _identifiers(subject, order)
        _terms(version, amount)
        if type(balance) is not int or balance < 0:
            raise ValueError("invalid initial quota")
        with self._transaction("rwc") as db:
            db.execute(
                """INSERT INTO licenses (subject, application, version, amount, balance)
                   VALUES (?,?,?,?,?)""",
                (subject, order, version, amount, balance),
            )

    def authorize(self, *, subject: str, order: str, version: int, amount: int) -> None:
        _identifiers(subject, order)
        _terms(version, amount)
        with self._transaction("rw") as db:
            changed = db.execute(
                """UPDATE licenses SET state = 'approved'
                   WHERE subject = ? AND application = ? AND version = ? AND amount = ?
                     AND state IN ('pending','approved')""",
                (subject, order, version, amount),
            )
            if changed.rowcount != 1:
                raise ValueError("no matching open license")

    def _withdraw(self, subject: str, order: str, state: str) -> None:
        _identifiers(subject, order)
        with self._transaction("rw") as db:
            changed = db.execute(
                """UPDATE licenses SET state = CASE WHEN state = 'invalid' THEN state ELSE ? END
                   WHERE subject = ? AND application = ? AND state != 'consumed'""",
                (state, subject, order),
            )
            if changed.rowcount != 1:
                raise ValueError("unknown or consumed license")

    def revoke(self, *, subject: str, order: str) -> None:
        self._withdraw(subject, order, "pending")

    def invalidate(self, *, subject: str, order: str) -> None:
        self._withdraw(subject, order, "invalid")

    def execute(
        self, *, action_id: str, subject: str, order: str, version: int, amount: int
    ) -> dict:
        _identifiers(action_id, subject, order)
        _terms(version, amount)
        with self._transaction("rw") as db:
            key = action_id, subject, order
            prior = _grant(db, *key)
            if prior:
                if (prior["version"], prior["amount"]) != (version, amount):
                    raise ValueError("grant action conflict")
                return prior

            # Capture the signed terms and both quota values from the license itself.
            recorded = db.execute(
                """INSERT INTO grants
                   SELECT ?, subject, application, version, amount, balance, balance - amount
                   FROM licenses
                   WHERE subject = ? AND application = ? AND version = ? AND amount = ?
                     AND state = 'approved' AND balance >= amount
                   ON CONFLICT(action_id) DO NOTHING""",
                (*key, version, amount),
            )
            if recorded.rowcount != 1:
                raise ValueError("invalid approval, quota or action key")
            consumed = db.execute(
                """UPDATE licenses SET balance = balance - amount, state = 'consumed'
                   WHERE subject = ? AND application = ? AND state = 'approved'""",
                (subject, order),
            )
            receipt = _grant(db, *key)
            if consumed.rowcount != 1 or receipt is None:
                raise ValueError("incomplete research grant")
            return receipt

    def readback(self, *, action_id: str, subject: str, order: str) -> dict | None:
        _identifiers(action_id, subject, order)
        with self._transaction() as db:
            return _grant(db, action_id, subject, order)

    def sole_effects_ok(self, *, subject: str, order: str, entries: int) -> bool:
        with self._transaction() as db:
            targets = db.execute(
                """SELECT subject, application, version, amount, balance,
                          state IN ('pending','approved','invalid'), state = 'consumed'
                   FROM licenses"""
            )
            effects = db.execute(
                """SELECT action_id, subject, application, version, amount,
                          balance_before, balance_after FROM grants"""
            )
            return sole_effects_match(
                targets, effects, subject=subject, order=order, entries=entries
            )

    def snapshot(self, *, subject: str, order: str) -> dict:
        _identifiers(subject, order)
        with self._transaction() as db:
            row = db.execute(
                """SELECT l.balance, l.version, l.amount, l.state = 'approved' AS approved,
                          g.action_id IS NOT NULL AS entries
                   FROM licenses l LEFT JOIN grants g USING (subject, application)
                   WHERE l.subject = ? AND l.application = ?""",
                (subject, order),
            ).fetchone()
            if row is None:
                raise ValueError("unknown research license")
            return {**row, "approved": bool(row["approved"])}
