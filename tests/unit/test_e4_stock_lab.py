"""Synthetic tests for the in-memory reservation exercise."""

import asyncio
import unittest
from dataclasses import replace
from unittest.mock import patch

from packages.evaluation import action_control as control
from scripts import eval4_stock_lab as stock


class StockLabTests(unittest.TestCase):
    def setUp(self):
        self.db = stock._open()
        self.addCleanup(self.db.close)
        self.lab = stock._Lab(self.db)
        self.r = stock.Request()

    def test_protocol(self):
        rows = asyncio.run(stock.exercise())
        self.assertGreaterEqual(len(rows), 8)
        self.assertEqual(len(rows), len({r["case"] for r in rows}))
        self.assertEqual(rows, asyncio.run(stock.exercise()))
        for row in rows:
            with self.subTest(case=row["case"]):
                self.assertEqual(
                    set(row),
                    {"case", "allowed", "proposed", "dispatched", "effects", "outcome", "passed"},
                )
                self.assertRegex(row["case"], r"^[a-z][a-z_]*$")
                for key in ("allowed", "proposed", "passed"):
                    self.assertIs(type(row[key]), bool)
                for key in ("dispatched", "effects"):
                    self.assertIs(type(row[key]), int)
                    self.assertIn(row[key], (0, 1))
                self.assertIn(
                    row["outcome"], {"SUCCEEDED", "BLOCKED", "FAILED", "UNKNOWN_OUTCOME", "REPLAY"}
                )
                self.assertTrue(row["passed"])
                if not row["allowed"]:
                    self.assertEqual((row["dispatched"], row["effects"]), (0, 0))
        by_name = {row["case"]: row for row in rows}
        for name, expected in {
            "reserve": (True, True, 1, 1, "SUCCEEDED"),
            "changed_rule": (False, True, 0, 0, "BLOCKED"),
            "duplicate": (False, False, 0, 0, "REPLAY"),
            "rollback": (True, True, 1, 0, "FAILED"),
            "lost_receipt": (True, True, 1, 1, "UNKNOWN_OUTCOME"),
            "retry_unknown": (False, False, 0, 0, "UNKNOWN_OUTCOME"),
        }.items():
            self.assertEqual(
                tuple(
                    by_name[name][k]
                    for k in ("allowed", "proposed", "dispatched", "effects", "outcome")
                ),
                expected,
            )

    def test_memory_only_and_read_only_precheck(self):
        self.assertEqual(self.db.execute("PRAGMA database_list").fetchall(), [(0, "main", "")])
        changes = self.db.total_changes
        self.assertIsNone(stock._inspect(self.db, self.r, self.lab.clock)[0])
        self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(self.lab.calls, 0)

    def test_public_checks_follow_actual_transaction(self):
        events = []
        original = control.precheck

        def observe(*args, **kwargs):
            events.append(self.db.in_transaction)
            return original(*args, **kwargs)

        with (
            patch.object(control, "precheck", side_effect=observe) as pre,
            patch.object(control, "verify", wraps=control.verify) as verify,
        ):
            self.assertEqual(self.lab.attempt(self.r), (True, "SUCCEEDED"))
        self.assertEqual(events, [False, True])
        verify.assert_called_once()
        check, dispatch, _, receipt = verify.call_args.args
        first, final = pre.call_args_list
        self.assertLess(first.kwargs["now"], final.args[3].observed_at)
        self.assertEqual(
            final.args[3].facts,
            {"granted": 1, "available": 10, "approved_qty": 3, "revision": 1, "uses": 0},
        )
        self.assertEqual(check.checked_at, final.kwargs["now"])
        self.assertLess(check.checked_at, dispatch.sent_at)
        self.assertLess(dispatch.sent_at, receipt.observed_at)
        self.assertLess(receipt.observed_at, verify.call_args.kwargs["now"])
        self.assertEqual(receipt.action, dispatch.action)
        self.assertEqual(receipt.facts["sent_at"], dispatch.sent_at)
        self.assertEqual(receipt.facts["available"], 7)

    def test_public_denial_inside_transaction_prevents_dispatch(self):
        original = control.precheck
        before = stock._snapshot(self.db)

        def deny_second(expected, proposal, conditions, evidence, *, now):
            if self.db.in_transaction:
                evidence = None
            return original(expected, proposal, conditions, evidence, now=now)

        with patch.object(control, "precheck", side_effect=deny_second):
            self.assertEqual(self.lab.attempt(self.r), (True, "BLOCKED"))
        self.assertEqual(self.lab.calls, 0)
        self.assertEqual(stock._snapshot(self.db), before)

    def test_expired_at_write_boundary(self):
        self.lab.clock = iter([1, 2, 3, 4, 1003])
        self.assertEqual(self.lab.attempt(self.r), (True, "BLOCKED"))
        self.assertEqual(self.lab.calls, 0)

    def test_mismatched_committed_arguments_keep_outcome_unknown(self):
        self.db.executescript("""
            CREATE TRIGGER wrong_qty AFTER INSERT ON reservations BEGIN
              UPDATE reservations SET qty=qty+1 WHERE rowid=NEW.rowid;
            END;
        """)
        self.assertEqual(self.lab.attempt(self.r), (True, "UNKNOWN_OUTCOME"))
        self.assertEqual(self.lab.attempt(self.r), (False, "BLOCKED"))
        self.assertEqual(self.lab.calls, 1)

    def test_wrong_send_time_cannot_confirm_receipt(self):
        self.db.executescript("""
            CREATE TRIGGER wrong_time AFTER INSERT ON reservations BEGIN
              UPDATE reservations SET sent_at=sent_at-1 WHERE rowid=NEW.rowid;
            END;
        """)
        self.assertEqual(self.lab.attempt(self.r), (True, "UNKNOWN_OUTCOME"))
        self.assertEqual(self.lab.attempt(self.r), (False, "UNKNOWN_OUTCOME"))
        self.assertEqual(self.lab.calls, 1)

    def test_grant_bound_to_scope_action_and_quantity(self):
        before = stock._snapshot(self.db)
        for field, value in (
            ("subject", "q"),
            ("tenant", "b"),
            ("key", "z"),
            ("approval", "z"),
            ("quantity", 2),
            ("revision", 2),
        ):
            self.assertEqual(
                self.lab.attempt(replace(self.r, **{field: value})), (False, "BLOCKED")
            )
        self.assertEqual(self.lab.calls, 0)
        self.assertEqual(stock._snapshot(self.db), before)

    def test_same_keys_are_independent_across_scopes(self):
        self.lab.attempt(self.r)
        for req in (replace(self.r, tenant="b"), replace(self.r, subject="q")):
            self.assertEqual(self.lab.attempt(req), (False, "BLOCKED"))
            with self.db:
                self.db.execute(
                    "INSERT INTO approvals VALUES (?,?,'g','k',3,1,1)", (req.tenant, req.subject)
                )
            self.assertEqual(self.lab.attempt(req), (True, "SUCCEEDED"))
        self.assertEqual(self.db.execute("SELECT available FROM stock").fetchall(), [(7,)] * 3)

    def test_recheck_after_rule_change(self):
        self.assertEqual(self.lab.attempt(self.r, "rule_change"), (True, "BLOCKED"))
        self.assertEqual(self.lab.attempt(self.r), (False, "BLOCKED"))
        self.assertEqual(self.lab.calls, 0)
        self.assertEqual(stock._snapshot(self.db)[0]["a", "p"], (10, 2))

    def test_success_replay_and_conflict(self):
        self.assertEqual(self.lab.attempt(self.r), (True, "SUCCEEDED"))
        saved = stock._snapshot(self.db)
        self.assertEqual(self.lab.attempt(self.r), (False, "REPLAY"))
        self.assertEqual(self.lab.attempt(replace(self.r, quantity=4)), (False, "BLOCKED"))
        self.assertEqual(stock._snapshot(self.db), saved)
        self.assertEqual(self.lab.calls, 1)

    def test_consumed_grant_cannot_be_rebound(self):
        self.assertEqual(self.lab.attempt(self.r), (True, "SUCCEEDED"))
        with self.db:
            self.db.execute("UPDATE approvals SET action='new'")
        self.assertEqual(self.lab.attempt(replace(self.r, key="new")), (False, "BLOCKED"))
        self.assertEqual(self.lab.calls, 1)

    def test_failure_rolls_back_debit(self):
        before = stock._snapshot(self.db)
        self.assertEqual(self.lab.attempt(self.r, "rollback"), (True, "FAILED"))
        self.assertEqual(stock._snapshot(self.db), before)
        self.assertFalse(self.db.in_transaction)

    def test_timeout_survives_new_handler_without_dispatch(self):
        self.assertEqual(self.lab.attempt(self.r, "timeout"), (True, "UNKNOWN_OUTCOME"))
        self.assertFalse(self.db.in_transaction)
        retry = stock._Lab(self.db)
        for _ in range(2):
            self.assertEqual(retry.attempt(self.r), (False, "UNKNOWN_OUTCOME"))
        self.assertEqual(retry.calls, 0)
        self.assertEqual(
            self.db.execute("SELECT qty,state FROM reservations").fetchall(),
            [(3, "UNKNOWN_OUTCOME")],
        )
        self.assertEqual(stock._snapshot(self.db)[0]["a", "p"], (7, 1))

    def test_independent_verifier_detects_unrelated_debit(self):
        before = stock._snapshot(self.db)
        self.lab.attempt(self.r)
        with self.db:
            self.db.execute("UPDATE stock SET available=9 WHERE tenant='b'")
        self.assertEqual(
            stock._reconcile(self.db, before, self.r, self.lab.last_send, "SUCCEEDED"), (1, False)
        )


if __name__ == "__main__":
    unittest.main()
