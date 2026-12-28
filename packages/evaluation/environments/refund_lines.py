"""Local synthetic refunds only. No payment adapter or production configuration.

Use a private SQLite file per simulation. The host binds authenticated identity
at construction. Seed, approval, revocation and condition updates are trusted
administrative operations, never tools exposed to the model. A lost response
requires readback by the original logical action ID and exact terms.
"""

import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from packages.agent_runtime import refund_authority as auth
from packages.agent_runtime.refund_authority import (
    RefundCondition,
    RefundGrant,
    RefundLine,
    RefundOrder,
    RefundScope,
    RefundTerms,
    decide_refund,
)


class RefundDenied(ValueError):
    """A definite business rejection. Storage and transport errors propagate."""


@dataclass(frozen=True, slots=True, repr=False)
class RefundReceipt:
    action_id: str
    terms: RefundTerms
    balance_before: int
    balance_after: int
    version_after: int
    lines: tuple[RefundLine, ...]


@dataclass(frozen=True, slots=True, repr=False)
class RefundSnapshot:
    balance: int
    version: int
    entries: int
    state: str
    approved: bool
    lines: tuple[RefundLine, ...]


# Individual statements preserve the seed transaction (executescript commits).
_SCHEMA = (
    "CREATE TABLE refund_lab_v1 (format INTEGER PRIMARY KEY) STRICT",
    "INSERT INTO refund_lab_v1 VALUES (1)",
    """CREATE TABLE orders (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, principal TEXT NOT NULL,
        conversation TEXT NOT NULL, order_id TEXT NOT NULL, version INTEGER NOT NULL,
        currency TEXT NOT NULL, balance INTEGER NOT NULL CHECK(balance >= 0),
        required TEXT NOT NULL, state TEXT NOT NULL, current_approval TEXT,
        UNIQUE(workspace, order_id)
    ) STRICT""",
    """CREATE TABLE items (
        oid INTEGER NOT NULL REFERENCES orders, pos INTEGER NOT NULL, line_id TEXT NOT NULL,
        balance INTEGER NOT NULL CHECK(balance >= 0), PRIMARY KEY(oid, line_id), UNIQUE(oid,pos)
    ) STRICT""",
    """CREATE TABLE approvals (
        approval TEXT PRIMARY KEY, oid INTEGER NOT NULL REFERENCES orders, version INTEGER NOT NULL,
        mode TEXT NOT NULL, currency TEXT NOT NULL, amount INTEGER NOT NULL,
        allocations TEXT NOT NULL,
        issued INTEGER NOT NULL, expires INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('active','revoked','consumed'))
    ) STRICT""",
    """CREATE TABLE evidence (
        approval TEXT NOT NULL REFERENCES approvals, key TEXT NOT NULL,
        satisfied INTEGER NOT NULL CHECK(satisfied IN (0,1)), PRIMARY KEY(approval,key)
    ) STRICT""",
    """CREATE TABLE refund_clicks (
        approval TEXT PRIMARY KEY REFERENCES approvals, handle TEXT UNIQUE NOT NULL,
        action_id TEXT UNIQUE NOT NULL, preview_hash TEXT NOT NULL,
        issued INTEGER NOT NULL, expires INTEGER NOT NULL,
        decision TEXT NOT NULL, execution TEXT NOT NULL, reason TEXT NOT NULL,
        invalidated INTEGER NOT NULL DEFAULT 0 CHECK(invalidated IN (0,1))
    ) STRICT""",
    """CREATE TABLE receipts (
        action_id TEXT PRIMARY KEY, approval TEXT NOT NULL UNIQUE REFERENCES approvals,
        balance_before INTEGER NOT NULL, balance_after INTEGER NOT NULL CHECK(balance_after >= 0),
        version_after INTEGER NOT NULL
    ) STRICT""",
    """CREATE TABLE movements (
        approval TEXT NOT NULL REFERENCES approvals, pos INTEGER NOT NULL,
        line_id TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount > 0),
        balance_before INTEGER NOT NULL, balance_after INTEGER NOT NULL CHECK(balance_after >= 0),
        CHECK(balance_before - balance_after = amount), PRIMARY KEY(approval,line_id),
        UNIQUE(approval,pos)
    ) STRICT""",
)


def _seconds() -> int:
    return int(time.time())


def _timestamp(value: int) -> int:
    if type(value) is not int or not 0 <= value <= auth._MAX_INT:
        raise RefundDenied("invalid_timestamp")
    return value


def _lines(db: sqlite3.Connection, oid: int) -> tuple[RefundLine, ...]:
    rows = db.execute(
        "SELECT line_id,balance FROM items WHERE oid=? AND balance>0 ORDER BY pos", (oid,)
    )
    return tuple(RefundLine(*row) for row in rows)


def _scope(row: sqlite3.Row, approval: str, version: int) -> RefundScope:
    return RefundScope(
        row["workspace"], row["principal"], row["conversation"], approval, row["order_id"], version
    )


def _approved_terms(row: sqlite3.Row, grant: sqlite3.Row) -> RefundTerms:
    return RefundTerms(
        _scope(row, grant["approval"], grant["version"]),
        grant["mode"],
        grant["currency"],
        grant["amount"],
        tuple(RefundLine(*pair) for pair in json.loads(grant["allocations"])),
    )


class RefundStore:
    def __init__(
        self,
        path: Path,
        *,
        workspace: str,
        principal: str,
        conversation: str,
        clock: Callable[[], int] = _seconds,
        fault: Callable[[str], None] | None = None,
    ) -> None:
        self._owner = (workspace, principal, conversation)
        if not isinstance(path, Path) or not all(map(auth._identifier, self._owner)):
            raise RefundDenied("invalid_store")
        self._uri = path.absolute().as_uri()
        self._clock = clock
        self._fault = fault

    def _inject(self, stage: str) -> None:
        if self._fault is not None:
            self._fault(stage)

    @contextmanager
    def _transaction(self, mode: str = "rw") -> Iterator[sqlite3.Connection]:
        with closing(
            sqlite3.connect(self._uri + "?mode=" + mode, uri=True, isolation_level=None)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
                if mode == "rwc" and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
                    for stmt in _SCHEMA:
                        db.execute(stmt)
                if not db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='refund_lab_v1'"
                ).fetchone() or [r[0] for r in db.execute("SELECT format FROM refund_lab_v1")] != [
                    1
                ]:
                    raise RefundDenied("foreign_store")
                yield db

    def _owns(self, scope: RefundScope) -> bool:
        return auth._scope(scope) and self._owner == (
            scope.workspace,
            scope.principal,
            scope.conversation,
        )

    def _order(self, db: sqlite3.Connection, order: str) -> sqlite3.Row:
        if not auth._identifier(order):
            raise RefundDenied("invalid_order")
        row = db.execute(
            """SELECT * FROM orders WHERE workspace=? AND principal=?
               AND conversation=? AND order_id=?""",
            (*self._owner, order),
        ).fetchone()
        if row is None:
            raise RefundDenied("order_unavailable")
        return row

    def _current(self, db: sqlite3.Connection, scope: RefundScope) -> sqlite3.Row:
        if not self._owns(scope):
            raise RefundDenied("scope_mismatch")
        row = self._order(db, scope.order)
        if row["version"] != scope.version or row["state"] != "open":
            raise RefundDenied("order_not_current")
        return row

    def seed(self, order: RefundOrder) -> None:
        if (
            type(order) is not RefundOrder
            or not self._owns(order.scope)
            or type(order.source) is not str
            or order.source != "order_db"
            or type(order.state) is not str
            or order.state != "open"
            or not auth._money(order)
            or not auth._allocated(order.lines, order.amount)
            or type(order.required_conditions) is not tuple
            or not all(map(auth._identifier, order.required_conditions))
            or len(set(order.required_conditions)) != len(order.required_conditions)
        ):
            raise RefundDenied("invalid_order")
        with self._transaction("rwc") as db:
            cursor = db.execute(
                """INSERT INTO orders(workspace,principal,conversation,order_id,version,currency,
                balance,required,state) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (
                    *self._owner,
                    order.scope.order,
                    order.scope.version,
                    order.currency,
                    order.amount,
                    json.dumps(order.required_conditions),
                    order.state,
                ),
            )
            if not cursor.rowcount:
                raise RefundDenied("order_exists")
            db.executemany(
                "INSERT INTO items VALUES(?,?,?,?)",
                [
                    (cursor.lastrowid, i, line.line_id, line.amount)
                    for i, line in enumerate(order.lines)
                ],
            )

    def authorize(self, grant: RefundGrant, *, expires_at: int) -> None:
        if (
            type(grant) is not RefundGrant
            or not auth._terms(grant.terms)
            or type(grant.source) is not str
            or grant.source != "approval_db"
            or grant.approved is not True
            or grant.revoked is not False
        ):
            raise RefundDenied("invalid_grant")
        terms = grant.terms
        scope = terms.scope
        with self._transaction() as db:
            row = self._current(db, scope)
            if db.execute(
                """SELECT 1 FROM refund_clicks JOIN approvals USING(approval)
                   WHERE oid=? AND execution IN ('CLAIMED','UNKNOWN_OUTCOME')""",
                (row["id"],),
            ).fetchone():
                raise RefundDenied("reconciliation_required")
            now = _timestamp(self._clock())
            if _timestamp(expires_at) <= now:
                raise RefundDenied("expired")
            if terms.currency != row["currency"] or (
                terms.mode == "full" and terms.amount != row["balance"]
            ):
                raise RefundDenied("order_mismatch")
            balances = {line.line_id: line.amount for line in _lines(db, row["id"])}
            if any(line.amount > balances.get(line.line_id, 0) for line in terms.lines):
                raise RefundDenied("line_unavailable")
            allocations = json.dumps([(line.line_id, line.amount) for line in terms.lines])
            if not db.execute(
                """INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?,'active')
                   ON CONFLICT DO NOTHING""",
                (
                    scope.approval,
                    row["id"],
                    scope.version,
                    terms.mode,
                    terms.currency,
                    terms.amount,
                    allocations,
                    now,
                    expires_at,
                ),
            ).rowcount:
                raise RefundDenied("approval_exists")
            db.execute(
                "UPDATE approvals SET status='revoked' WHERE approval=? AND status='active'",
                (row["current_approval"],),
            )
            db.execute(
                "UPDATE orders SET current_approval=? WHERE id=?", (scope.approval, row["id"])
            )

    def _active(self, db: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
        grant = db.execute(
            """SELECT * FROM approvals WHERE oid=? AND approval=? AND version=?
               AND status='active'""",
            (row["id"], row["current_approval"], row["version"]),
        ).fetchone()
        if grant is None:
            raise RefundDenied("inactive_grant")
        if not grant["issued"] <= _timestamp(self._clock()) < grant["expires"]:
            raise RefundDenied("expired")
        return grant

    def set_condition(self, check: RefundCondition) -> None:
        if (
            type(check) is not RefundCondition
            or type(check.source) is not str
            or check.source != "business_db"
            or type(check.satisfied) is not bool
            or not auth._identifier(check.key)
        ):
            raise RefundDenied("invalid_condition")
        with self._transaction() as db:
            row = self._current(db, check.scope)
            grant = self._active(db, row)
            if grant["approval"] != check.scope.approval or check.key not in json.loads(
                row["required"]
            ):
                raise RefundDenied("condition_mismatch")
            db.execute(
                """INSERT INTO evidence VALUES(?,?,?)
                   ON CONFLICT(approval,key) DO UPDATE SET satisfied=excluded.satisfied""",
                (grant["approval"], check.key, check.satisfied),
            )
            if not check.satisfied:
                db.execute(
                    "UPDATE refund_clicks SET invalidated=1 WHERE approval=?",
                    (grant["approval"],),
                )

    def revoke(self, scope: RefundScope) -> None:
        with self._transaction() as db:
            row = self._current(db, scope)
            if row["current_approval"] != scope.approval:
                raise RefundDenied("inactive_grant")
            db.execute(
                """UPDATE approvals SET status='revoked' WHERE oid=? AND approval=?
                   AND status='active'""",
                (row["id"], scope.approval),
            )
            db.execute("UPDATE orders SET current_approval=NULL WHERE id=?", (row["id"],))

    def snapshot(self, order: str) -> RefundSnapshot:
        with self._transaction("ro") as db:
            row = self._order(db, order)
            count = db.execute(
                "SELECT count(*) FROM receipts JOIN approvals USING(approval) WHERE oid=?",
                (row["id"],),
            ).fetchone()[0]
            try:
                self._active(db, row)
            except RefundDenied:
                active = False
            else:
                active = True
            return RefundSnapshot(
                row["balance"], row["version"], count, row["state"], active, _lines(db, row["id"])
            )

    def _prior(
        self, db: sqlite3.Connection, action_id: str, request: RefundTerms
    ) -> RefundReceipt | None:
        if (
            not auth._identifier(action_id)
            or not auth._terms(request)
            or not self._owns(request.scope)
        ):
            raise RefundDenied("invalid_request")
        stored = db.execute(
            "SELECT * FROM receipts JOIN approvals USING(approval) WHERE action_id=?", (action_id,)
        ).fetchone()
        if stored is None:
            return None
        row = self._order(db, request.scope.order)
        if row["id"] != stored["oid"] or _approved_terms(row, stored) != request:
            raise RefundDenied("action_conflict")
        lines = db.execute(
            "SELECT line_id,amount FROM movements WHERE approval=? ORDER BY pos",
            (stored["approval"],),
        )
        return RefundReceipt(
            action_id,
            request,
            stored["balance_before"],
            stored["balance_after"],
            stored["version_after"],
            tuple(RefundLine(*line) for line in lines),
        )

    def readback(self, *, action_id: str, request: RefundTerms) -> RefundReceipt | None:
        with self._transaction("ro") as db:
            try:
                return self._prior(db, action_id, request)
            except RefundDenied:
                return None

    def execute(self, *, action_id: str, request: RefundTerms) -> RefundReceipt:
        with self._transaction() as db:
            prior = self._prior(db, action_id, request)
            if prior is not None:
                return prior
            if db.execute(
                "SELECT 1 FROM refund_clicks WHERE approval=? OR action_id=?",
                (request.scope.approval, action_id),
            ).fetchone():
                raise RefundDenied("confirmation_required")
            oid, receipt, _ = self._prepare(db, action_id, request)
            self._write(db, oid, receipt)
        self._inject("after_commit")
        return receipt

    def _prepare(
        self, db: sqlite3.Connection, action_id: str, request: RefundTerms
    ) -> tuple[int, RefundReceipt, tuple[RefundCondition, ...]]:
        """Check authority and derive exact allocations in the caller's transaction."""
        row = self._current(db, request.scope)
        grant = self._active(db, row)
        terms = _approved_terms(row, grant)
        scope = _scope(row, row["current_approval"], row["version"])
        order = RefundOrder(
            scope,
            row["currency"],
            row["balance"],
            _lines(db, row["id"]),
            tuple(json.loads(row["required"])),
            row["state"],
            "order_db",
        )
        checks = tuple(
            RefundCondition(scope, key, value == 1, "business_db")
            for key, value in db.execute(
                "SELECT key,satisfied FROM evidence WHERE approval=? ORDER BY key",
                (scope.approval,),
            )
        )
        decision = decide_refund(
            request, order, RefundGrant(terms, True, False, "approval_db"), checks
        )
        if not decision.allowed:
            raise RefundDenied(decision.reason)
        if scope.version == auth._MAX_INT:
            raise RefundDenied("version_exhausted")
        receipt = RefundReceipt(
            action_id,
            terms,
            order.amount,
            order.amount - terms.amount,
            scope.version + 1,
            terms.lines if terms.mode == "lines" else order.lines,
        )
        return row["id"], receipt, checks

    def _write(self, db: sqlite3.Connection, oid: int, receipt: RefundReceipt) -> None:
        scope = receipt.terms.scope
        now = _timestamp(self._clock())
        if not db.execute(
            """UPDATE approvals SET status='consumed' WHERE oid=? AND approval=? AND status='active'
               AND issued<=? AND ?<expires""",
            (oid, scope.approval, now, now),
        ).rowcount:
            raise RefundDenied("inactive_grant")
        self._inject("after_consume")
        for pos, line in enumerate(receipt.lines):
            changed = db.execute(
                """UPDATE items SET balance=balance-? WHERE oid=? AND line_id=? AND balance>=?
                   RETURNING balance""",
                (line.amount, oid, line.line_id, line.amount),
            ).fetchone()
            if changed is None:
                raise RefundDenied("line_unavailable")
            db.execute(
                "INSERT INTO movements VALUES(?,?,?,?,?,?)",
                (
                    scope.approval,
                    pos,
                    line.line_id,
                    line.amount,
                    changed[0] + line.amount,
                    changed[0],
                ),
            )
            self._inject("after_line")
        db.execute(
            "UPDATE orders SET version=?,balance=?,state=?,current_approval=NULL WHERE id=?",
            (
                receipt.version_after,
                receipt.balance_after,
                "open" if receipt.balance_after else "refunded",
                oid,
            ),
        )
        self._inject("after_balance")
        db.execute(
            "INSERT INTO receipts VALUES(?,?,?,?,?)",
            (
                receipt.action_id,
                scope.approval,
                receipt.balance_before,
                receipt.balance_after,
                receipt.version_after,
            ),
        )
        self._inject("after_receipt")
