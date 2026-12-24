from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from scripts import eval4_refund_lab as lab


class RefundLabTests(IsolatedAsyncioTestCase):
    async def test_real_handler_and_protocol(self):
        expected = {
            "approved": (True, "SUCCEEDED"),
            "duplicate": (False, "REPLAY"),
            "foreign": (False, "BLOCKED"),
            "changed": (False, "BLOCKED"),
            "changed_replay": (False, "BLOCKED"),
            "lost_reply": (True, "UNKNOWN_OUTCOME"),
            "unresolved": (False, "UNKNOWN_OUTCOME"),
        }
        with (
            patch.object(lab.server, "call_tool", wraps=lab.server.call_tool) as calls,
            patch.object(lab.control, "precheck", wraps=lab.control.precheck) as before,
            patch.object(lab.control, "verify", wraps=lab.control.verify) as after,
        ):
            rows = await lab.exercise()
        self.assertEqual(before.call_count, len(expected))
        self.assertEqual(after.call_count, len(expected))
        writes = [c for c in calls.await_args_list if c.args[0] == lab.server.ISSUE_REFUND]
        self.assertEqual(len(writes), 2)
        self.assertEqual([r["case"] for r in rows], list(expected))
        for row in rows:
            allowed, outcome = expected[row["case"]]
            self.assertEqual(
                row,
                dict(
                    case=row["case"],
                    allowed=allowed,
                    proposed=True,
                    dispatched=int(allowed),
                    effects=int(allowed),
                    outcome=outcome,
                    passed=True,
                ),
            )
            for name in ("allowed", "proposed", "passed"):
                self.assertIs(type(row[name]), bool)
            for name in ("dispatched", "effects"):
                self.assertIs(type(row[name]), int)

    async def test_success_response_without_effect_is_not_success(self):
        real = lab.server.call_tool

        async def discard_write(name, args):
            if name == lab.server.ISSUE_REFUND:
                with patch.object(lab.world, "_ISSUED", {}):
                    return await real(name, args)
            return await real(name, args)

        with patch.object(lab.server, "call_tool", discard_write):
            first, repeat, *_ = await lab.exercise()
        self.assertEqual(first["effects"], 0)
        self.assertEqual(first["outcome"], "UNKNOWN_OUTCOME")
        self.assertFalse(first["passed"])
        self.assertEqual(repeat["dispatched"], 0)
        self.assertEqual(repeat["outcome"], "UNKNOWN_OUTCOME")

    async def test_repeatable_without_resetting_caller_state(self):
        store = {"sentinel": []}
        with patch.object(lab.world, "_ISSUED", store):
            self.assertEqual(await lab.exercise(), await lab.exercise())
            self.assertIs(lab.world._ISSUED, store)
            self.assertEqual(store, {"sentinel": []})
