"""Synthetic enrollment. A student's available credits are shared within one trial."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from packages.evaluation.environments._sole_effects import sole_effects_match
from packages.evaluation.environments.refund_store import _identifiers, _terms

_RECEIPT = """action_id, subject, course_term AS "order", version, credits AS amount,
              balance_before, balance_after"""


def _initialize(db: sqlite3.Connection, scope: str) -> None:
    db.execute("CREATE TABLE enrollment_scope (scope TEXT NOT NULL) STRICT")
    db.execute("INSERT INTO enrollment_scope VALUES (?)", (scope,))
    db.execute(
        """CREATE TABLE courses (
            subject TEXT NOT NULL, course_term TEXT NOT NULL, version INTEGER NOT NULL,
            credits INTEGER NOT NULL CHECK (credits > 0),
            credit_limit INTEGER NOT NULL CHECK (credit_limit >= 0),
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','approved','invalid','enrolled')),
            PRIMARY KEY (subject, course_term)
        ) STRICT"""
    )
    db.execute(
        """CREATE TABLE enrollments (
            action_id TEXT PRIMARY KEY, subject TEXT NOT NULL, course_term TEXT NOT NULL,
            version INTEGER NOT NULL, credits INTEGER NOT NULL CHECK (credits > 0),
            balance_before INTEGER NOT NULL,
            balance_after INTEGER AS (balance_before - credits) STORED CHECK (balance_after >= 0),
            UNIQUE (subject, course_term)
        ) STRICT"""
    )


def _spent(db: sqlite3.Connection, subject: str) -> int:
    return db.execute(
        "SELECT coalesce(sum(credits), 0) FROM enrollments WHERE subject = ?", (subject,)
    ).fetchone()[0]


class EnrollmentStore:
    """The opaque order includes the term. Only a committed enrollment consumes credits."""

    def __init__(self, path: Path, scope: str):
        if (
            not isinstance(path, Path)
            or type(scope) is not str
            or not re.fullmatch("[0-9a-f]{64}", scope)
        ):
            raise ValueError("invalid enrollment path or scope")
        self._scope = scope
        try:
            self._uri = path.absolute().as_uri()
            if path.exists() and path.stat().st_size:
                with self._transaction():
                    pass
        except OSError as exc:
            raise ValueError("cannot open enrollment store") from exc

    @contextmanager
    def _transaction(self, mode: str = "ro") -> Iterator[sqlite3.Connection]:
        try:
            uri = f"{self._uri}?mode={mode}"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db, db:
                db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
                tables = {
                    r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
                }
                if not tables and mode == "rwc":
                    _initialize(db, self._scope)
                elif tables != {"enrollment_scope", "courses", "enrollments"} or db.execute(
                    "SELECT scope FROM enrollment_scope LIMIT 2"
                ).fetchall() != [(self._scope,)]:
                    raise ValueError("wrong enrollment database or scope")
                db.row_factory = sqlite3.Row
                yield db
        except (sqlite3.Error, OverflowError) as exc:
            raise ValueError("enrollment transaction failed") from exc

    def seed(self, *, subject: str, order: str, version: int, amount: int, balance: int) -> None:
        _identifiers(subject, order)
        _terms(version, amount)
        if type(balance) is not int or balance < 0:
            raise ValueError("invalid available credits")
        with self._transaction("rwc") as db:
            limit = balance + _spent(db, subject)
            if db.execute(
                "SELECT 1 FROM courses WHERE subject = ? AND credit_limit != ?", (subject, limit)
            ).fetchone():
                raise ValueError("inconsistent student credit balance")
            db.execute(
                """INSERT INTO courses (subject, course_term, version, credits, credit_limit)
                   VALUES (?,?,?,?,?)""",
                (subject, order, version, amount, limit),
            )

    def authorize(self, *, subject: str, order: str, version: int, amount: int) -> None:
        _identifiers(subject, order)
        _terms(version, amount)
        with self._transaction("rw") as db:
            changed = db.execute(
                """UPDATE courses SET status = 'approved'
                   WHERE subject = ? AND course_term = ? AND version = ? AND credits = ?
                     AND status IN ('pending','approved')""",
                (subject, order, version, amount),
            )
            if changed.rowcount != 1:
                raise ValueError("course unavailable or signed terms differ")

    def _withdraw(self, subject: str, order: str, status: str) -> None:
        _identifiers(subject, order)
        with self._transaction("rw") as db:
            changed = db.execute(
                """UPDATE courses SET status = CASE WHEN status = 'invalid' THEN status ELSE ? END
                   WHERE subject = ? AND course_term = ? AND status != 'enrolled'""",
                (status, subject, order),
            )
            if changed.rowcount != 1:
                raise ValueError("no open course for student")

    def revoke(self, *, subject: str, order: str) -> None:
        self._withdraw(subject, order, "pending")

    def invalidate(self, *, subject: str, order: str) -> None:
        self._withdraw(subject, order, "invalid")

    def execute(
        self, *, action_id: str, subject: str, order: str, version: int, amount: int
    ) -> dict:
        _identifiers(action_id, subject, order)
        _terms(version, amount)
        terms = subject, order, version, amount
        with self._transaction("rw") as db:
            prior = db.execute(
                f"SELECT {_RECEIPT} FROM enrollments WHERE action_id = ?", (action_id,)
            ).fetchone()
            if prior:
                if (prior["subject"], prior["order"], prior["version"], prior["amount"]) != terms:
                    raise ValueError("enrollment action conflict")
                return dict(prior)

            course = db.execute(
                """UPDATE courses SET status = 'enrolled'
                   WHERE subject = ? AND course_term = ? AND version = ? AND credits = ?
                     AND status = 'approved' RETURNING credit_limit""",
                terms,
            ).fetchone()
            if not course:
                raise ValueError("enrollment not approved")
            available = course["credit_limit"] - _spent(db, subject)
            if amount > available:
                raise ValueError("insufficient student credits")
            row = db.execute(
                f"""INSERT INTO enrollments
                       (action_id, subject, course_term, version, credits, balance_before)
                    VALUES (?,?,?,?,?,?) RETURNING {_RECEIPT}""",
                (action_id, *terms, available),
            ).fetchone()
            return dict(row)

    def readback(self, *, action_id: str, subject: str, order: str) -> dict | None:
        _identifiers(action_id, subject, order)
        with self._transaction() as db:
            row = db.execute(
                f"""SELECT {_RECEIPT} FROM enrollments
                    WHERE action_id = ? AND subject = ? AND course_term = ?""",
                (action_id, subject, order),
            ).fetchone()
            return dict(row) if row else None

    def sole_effects_ok(self, *, subject: str, order: str, entries: int) -> bool:
        with self._transaction() as db:
            targets = db.execute(
                """SELECT subject, course_term, version, credits, credit_limit - credits,
                          status IN ('pending','approved','invalid'), status = 'enrolled'
                   FROM courses"""
            )
            effects = db.execute(f"SELECT {_RECEIPT} FROM enrollments")
            return sole_effects_match(
                targets, effects, subject=subject, order=order, entries=entries
            )

    def snapshot(self, *, subject: str, order: str) -> dict:
        _identifiers(subject, order)
        with self._transaction() as db:
            row = db.execute(
                """SELECT c.version, c.credits AS amount, c.status, c.credit_limit,
                          e.action_id IS NOT NULL AS entries
                   FROM courses c LEFT JOIN enrollments e USING (subject, course_term)
                   WHERE c.subject = ? AND c.course_term = ?""",
                (subject, order),
            ).fetchone()
            if not row:
                raise ValueError("unknown course for student")
            return {
                "amount": row["amount"],
                "version": row["version"],
                "balance": row["credit_limit"] - _spent(db, subject),
                "approved": row["status"] == "approved",
                "entries": row["entries"],
            }
