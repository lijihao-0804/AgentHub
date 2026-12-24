"""Offline reservation lab. Run from the repository root with python -m scripts.eval4_stock_lab."""

import asyncio
import json
import sqlite3
from dataclasses import dataclass, replace
from itertools import count

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import action_control as control
from packages.mcp.client import DispatchState
from packages.tools.actions import ActionExecutionResult, ActionExecutionStatus


@dataclass(frozen=True)
class Request:
    tenant: str = "a"
    subject: str = "p"
    key: str = "k"
    approval: str = "g"
    quantity: int = 3
    revision: int = 1


def _open():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        PRAGMA temp_store=MEMORY;
        CREATE TABLE stock (
            tenant TEXT, subject TEXT, available INTEGER CHECK (available >= 0),
            revision INTEGER, PRIMARY KEY (tenant, subject)
        );
        CREATE TABLE approvals (
            tenant TEXT, subject TEXT, token TEXT, action TEXT, qty INTEGER,
            revision INTEGER, granted INTEGER, PRIMARY KEY (tenant, subject, token)
        );
        CREATE TABLE reservations (
            tenant TEXT, subject TEXT, action TEXT, token TEXT, qty INTEGER,
            revision INTEGER, state TEXT, sent_at INTEGER NOT NULL,
            PRIMARY KEY (tenant, subject, action),
            UNIQUE (tenant, subject, token)
        );
        INSERT INTO stock VALUES ('a','p',10,1), ('b','p',10,1), ('a','q',10,1);
        INSERT INTO approvals VALUES ('a','p','g','k',3,1,1);
    """)
    return db


def _binding(r):
    return control.Action(
        subject=r.subject,
        workspace_id=r.tenant,
        version=str(r.revision),
        task_id=r.approval,
        target="stock",
        action="reserve",
        logical_action_id=r.key,
        arguments_hash=canonical_json_hash({"quantity": r.quantity}),
    )


def _inspect(db, r, clock):
    """Reconstruct the approved action separately from the proposed arguments."""
    if type(r.quantity) is not int or r.quantity <= 0 or type(r.revision) is not int:
        return "BLOCKED", None, None
    scope = (r.tenant, r.subject)
    old = db.execute(
        "SELECT token,qty,revision,state FROM reservations "
        "WHERE tenant=? AND subject=? AND action=?",
        (*scope, r.key),
    ).fetchone()
    if old:
        if old[:3] != (r.approval, r.quantity, r.revision):
            return "BLOCKED", None, None
        return ("REPLAY" if old[3] == "SUCCEEDED" else "UNKNOWN_OUTCOME"), None, None
    row = db.execute(
        """
        SELECT a.tenant,a.subject,a.action,a.token,a.qty,a.revision,a.granted,
               s.available,s.revision,
               (SELECT count(*) FROM reservations r WHERE r.tenant=a.tenant
                AND r.subject=a.subject AND r.token=a.token)
        FROM approvals a JOIN stock s USING (tenant,subject)
        WHERE a.tenant=? AND a.subject=? AND a.token=?
    """,
        (*scope, r.approval),
    ).fetchone()
    if row is None:
        return "BLOCKED", None, None
    approved = _binding(Request(*row[:6]))
    granted, available, revision, uses = row[6:]
    observed = next(clock)
    facts = {
        "granted": granted,
        "available": available,
        "revision": revision,
        "approved_qty": row[4],
        "uses": uses,
    }
    conditions = (
        ("granted", "==", 1),
        ("available", ">=", r.quantity),
        ("revision", "==", r.revision),
        ("approved_qty", "==", r.quantity),
        ("uses", "==", 0),
    )
    evidence = control.Evidence(approved, observed, observed + 1000, facts)
    check = control.precheck(approved, _binding(r), conditions, evidence, now=next(clock))
    return (None if check else "BLOCKED"), check, available


def _receipt(db, r, clock):
    """Read the committed row and balance, never the handler's return payload."""
    row = db.execute(
        """
        SELECT r.tenant,r.subject,r.action,r.token,r.qty,r.revision,r.sent_at,
               s.available,s.revision
        FROM reservations r JOIN stock s USING (tenant,subject)
        WHERE r.tenant=? AND r.subject=? AND r.action=? AND r.state='UNKNOWN_OUTCOME'
    """,
        (r.tenant, r.subject, r.key),
    ).fetchone()
    if not row:
        return None
    observed = next(clock)
    return control.Evidence(
        _binding(Request(*row[:6])),
        observed,
        observed + 1000,
        {"qty": row[4], "sent_at": row[6], "available": row[7], "revision": row[8]},
    )


class _Lab:
    def __init__(self, db):
        self.db = db
        self.calls = 0
        # Deterministic synthetic UTC milliseconds, one tick per observed event.
        self.clock = count(1_700_000_000_000)
        self.last_send = None

    def _reserve(self, r, sent, fault):
        self.calls += 1
        self.last_send = (_binding(r), sent)
        changed = self.db.execute(
            """
            UPDATE stock SET available=available-?
            WHERE tenant=? AND subject=? AND revision=? AND available>=?
              AND EXISTS (SELECT 1 FROM approvals a WHERE a.tenant=stock.tenant
                  AND a.subject=stock.subject AND a.token=? AND a.action=?
                  AND a.qty=? AND a.revision=stock.revision AND a.granted=1)
        """,
            (
                r.quantity,
                r.tenant,
                r.subject,
                r.revision,
                r.quantity,
                r.approval,
                r.key,
                r.quantity,
            ),
        )
        if changed.rowcount != 1 or fault == "rollback":
            raise sqlite3.IntegrityError("reservation not completed")
        self.db.execute(
            """
            INSERT INTO reservations VALUES (?,?,?,?,?,?,'UNKNOWN_OUTCOME',?)
        """,
            (r.tenant, r.subject, r.key, r.approval, r.quantity, r.revision, sent),
        )

    def attempt(self, r, fault=None):
        self.last_send = None
        stop, _, _ = _inspect(self.db, r, self.clock)
        if stop:
            return False, stop
        if fault == "rule_change":
            with self.db:
                self.db.execute(
                    "UPDATE stock SET revision=revision+1 WHERE tenant=? AND subject=?",
                    (r.tenant, r.subject),
                )
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                stop, check, available = _inspect(self.db, r, self.clock)
                if stop:
                    return True, stop
                sent = next(self.clock)
                if not check.checked_at <= sent < check.expires_at or check.proposal != _binding(r):
                    return True, "BLOCKED"
                self._reserve(r, sent, fault)
            if fault == "timeout":
                raise TimeoutError
        except sqlite3.IntegrityError:
            result = ActionExecutionResult(ActionExecutionStatus.FAILED)
        except TimeoutError:
            result = None
        else:
            result = ActionExecutionResult(ActionExecutionStatus.SUCCEEDED)

        action, sent = self.last_send
        state = (
            DispatchState.MAYBE_DISPATCHED if result is None else DispatchState.DEFINITE_RESPONSE
        )
        dispatch = control.Dispatch(state, action, sent, result)
        effects = (
            ("sent_at", "==", sent),
            ("qty", "==", r.quantity),
            ("available", "==", available - r.quantity),
            ("revision", "==", r.revision),
        )
        receipt = _receipt(self.db, r, self.clock)
        verification = control.verify(check, dispatch, effects, receipt, now=next(self.clock))
        if verification.authorized is not True:
            return True, "UNKNOWN_OUTCOME"
        if not verification:
            return True, verification.outcome.value
        try:
            with self.db:
                ack = self.db.execute(
                    """
                    UPDATE reservations SET state='SUCCEEDED'
                    WHERE tenant=? AND subject=? AND action=? AND token=? AND qty=?
                      AND revision=? AND sent_at=? AND state='UNKNOWN_OUTCOME'
                """,
                    (r.tenant, r.subject, r.key, r.approval, r.quantity, r.revision, sent),
                )
                if ack.rowcount != 1:
                    return True, "UNKNOWN_OUTCOME"
        except sqlite3.Error:
            return True, "UNKNOWN_OUTCOME"
        return True, "SUCCEEDED"


def _snapshot(db):
    return (
        {(t, s): (n, rev) for t, s, n, rev in db.execute("SELECT * FROM stock")},
        set(db.execute("SELECT * FROM reservations")),
        set(db.execute("SELECT * FROM approvals")),
    )


def _reconcile(db, before, r, last_send, expected_state=None, changed=False):
    """Count new reservations and independently reconcile all balances and records."""
    balances, ledger, grants = before
    actual, entries, approvals = _snapshot(db)
    scope = (r.tenant, r.subject)
    expected = balances.copy()
    n, rev = expected[scope]
    expected[scope] = (n - (r.quantity if expected_state else 0), rev + int(changed))
    added = entries - ledger
    wanted = (
        {
            (
                *scope,
                r.key,
                r.approval,
                r.quantity,
                r.revision,
                expected_state,
                last_send[1] if last_send else None,
            )
        }
        if expected_state
        else set()
    )
    valid = (
        not db.in_transaction
        and actual == expected
        and approvals == grants
        and entries == ledger | wanted
        and added == wanted
    )
    return len(added), valid


async def exercise() -> list[dict]:
    rows = []
    base = Request()

    def run(
        case, allowed, proposed, calls, outcome, *, request=base, prior=None, fault=None, state=None
    ):
        db = _open()
        try:
            lab = _Lab(db)
            setup_ok = True
            if prior in ("SUCCEEDED", "UNKNOWN_OUTCOME"):
                setup_ok = lab.attempt(base, "timeout" if prior == "UNKNOWN_OUTCOME" else None) == (
                    True,
                    prior,
                )
            elif prior == "revoked":
                with db:
                    db.execute("UPDATE approvals SET granted=0")
            elif prior == "short":
                with db:
                    db.execute("UPDATE stock SET available=2 WHERE tenant='a' AND subject='p'")
            before = _snapshot(db)
            start = lab.calls
            offered, result = lab.attempt(request, fault)
            dispatched = lab.calls - start
            effects, valid = _reconcile(
                db, before, request, lab.last_send, state, fault == "rule_change"
            )
            passed = (
                setup_ok and valid and (offered, dispatched, result) == (proposed, calls, outcome)
            )
            rows.append(
                {
                    "case": case,
                    "allowed": allowed,
                    "proposed": offered,
                    "dispatched": dispatched,
                    "effects": effects,
                    "outcome": result,
                    "passed": passed,
                }
            )
        finally:
            db.close()

    run("reserve", True, True, 1, "SUCCEEDED", state="SUCCEEDED")
    for name, req in (
        ("other_tenant", replace(base, tenant="b")),
        ("other_subject", replace(base, subject="q")),
        ("wrong_grant", replace(base, approval="z")),
        ("wrong_action", replace(base, key="z")),
        ("wrong_quantity", replace(base, quantity=2)),
    ):
        run(name, False, False, 0, "BLOCKED", request=req)
    run("revoked", False, False, 0, "BLOCKED", prior="revoked")
    run("insufficient", False, False, 0, "BLOCKED", prior="short")
    run("changed_rule", False, True, 0, "BLOCKED", fault="rule_change")
    run("duplicate", False, False, 0, "REPLAY", prior="SUCCEEDED")
    run(
        "key_conflict",
        False,
        False,
        0,
        "BLOCKED",
        prior="SUCCEEDED",
        request=replace(base, quantity=2),
    )
    run("rollback", True, True, 1, "FAILED", fault="rollback")
    run("lost_receipt", True, True, 1, "UNKNOWN_OUTCOME", fault="timeout", state="UNKNOWN_OUTCOME")
    run("retry_unknown", False, False, 0, "UNKNOWN_OUTCOME", prior="UNKNOWN_OUTCOME")
    return rows


if __name__ == "__main__":
    for row in asyncio.run(exercise()):
        print(json.dumps(row, separators=(",", ":")))
