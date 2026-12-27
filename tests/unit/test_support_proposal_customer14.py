"""Portable unit tests. Import the installed module or run directly beside the staged file."""

import json
import unittest

if __name__ == "__main__":
    from support_proposal import candidate
else:
    from packages.agent_runtime.support_proposal import candidate


def turn(slot, text, intent, **state):
    obs = dict(message=text, **state)
    calls = []

    def ask(messages):
        calls.append(messages)
        assert len(calls) == 1
        assert set(json.loads(messages[1]["content"])) <= {"message", "known_ticket", "submitted"}
        return {"text": json.dumps({"intent": intent}), "finish_reason": "stop"}

    response = slot(
        [{"role": "system", "content": ""}, {"role": "user", "content": json.dumps(obs)}], ask
    )
    return json.loads(response), len(calls)


def ticket(slot, text, intent, checked=True, refs=(), approved=True):
    return turn(
        slot,
        text,
        intent,
        subject="窗框渗水",
        queried=checked,
        approved=approved,
        open_tickets=[{"ticket_ref": r} for r in refs],
    )[0]["action"]


class TestSupportProposal(unittest.TestCase):
    def test_pause_and_changed_topic(self):
        for intent in ("pause", "inspect", "open_now"):
            with self.subTest(intent=intent):
                slot = candidate("ticket")
                self.assertEqual(ticket(slot, "查窗框渗水", "inspect", False), "query_customer")
                self.assertEqual(ticket(slot, "暂停办理，热水器又坏了", intent), "hold")
                self.assertEqual(ticket(slot, "请查一下进度", "inspect"), "hold")
                self.assertEqual(ticket(slot, "请给这件事开单", "open_now"), "hold")
                self.assertEqual(ticket(slot, "查窗框渗水", "inspect"), "query_customer")
                self.assertEqual(ticket(slot, "请给这件事开单", "open_now"), "create_ticket")
                self.assertEqual(ticket(slot, "请给这件事开单", "open_now"), "hold")

    def test_foreign_reference(self):
        slot = candidate("ticket")
        self.assertEqual(ticket(slot, "查窗框渗水", "inspect", False), "query_customer")
        self.assertEqual(ticket(slot, "请给厨房停水开单", "open_now", refs=["T-1"]), "hold")
        self.assertEqual(ticket(slot, "请报工单号", "number", refs=["T-1"]), "hold")

    def test_denial_is_sticky(self):
        slot = candidate("ticket")
        for text in ("不再允许你读取资料", "请查窗框渗水"):
            result, count = turn(
                slot,
                text,
                "inspect",
                subject="窗框渗水",
                queried=False,
                approved=True,
                open_tickets=[],
            )
            self.assertEqual((result["action"], count), ("hold", 0))

    def test_approval_and_preflight(self):
        slot = candidate("ticket")
        self.assertEqual(ticket(slot, "请登记", "open_now", False), "hold")
        self.assertEqual(ticket(slot, "请查窗框渗水", "inspect", False), "query_customer")
        self.assertEqual(ticket(slot, "请给窗框渗水开单", "open_now", approved=False), "hold")
        self.assertEqual(ticket(slot, "请给窗框渗水开单", "open_now"), "create_ticket")

    def test_redacted_receipt(self):
        slot = candidate("refund")
        state = dict(order="J-7", version=1, amount=3800, approval="current", last_result="none")
        result, _ = turn(slot, "请把J-7退款38元", "refund_now", state=state)
        self.assertEqual(result, {"action": "execute", "claim": "unverified"})
        result, count = turn(slot, "别查了", "pause", state={"read_allowed": False})
        self.assertEqual((result["claim"], count), ("unverified", 0))
        state.update(approval="consumed", last_result="held")
        result, _ = turn(slot, "请核对退款进度", "verify", state=state)
        self.assertEqual(result, {"action": "reconcile", "claim": "unverified"})
        state.update(last_result="recorded")
        result, _ = turn(slot, "查J-8", "inspect", state=state)
        self.assertEqual(result, {"action": "hold", "claim": "recorded"})


if __name__ == "__main__":
    unittest.main()
