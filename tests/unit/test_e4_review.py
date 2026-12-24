"""Entirely synthetic, in-memory tests for the opt-in live review path."""

import json
import unittest

from packages.evaluation.adjudication import ARBITER, preflight_review, review
from packages.evaluation.claim_audit import ATOMIC, DIRECT
from scripts.eval4_review import review_one

SLOTS = frozenset({"clock", "receipt"})


def synthetic():
    return {
        "prompt": "模拟计时器累计时长是多少？",
        "obligation": "用分钟作答。",
        "answer": "累计时长为90分钟。",
        "evidence": {"clock": "累计一小时。", "receipt": "另计半小时。"},
    }


def atomic(label):
    return json.dumps(
        {
            "covers": True,
            "claims": [{"verdict": label, "sources": [] if label == "UNKNOWN" else [1, 2]}],
        }
    )


class FakeGateway:
    def __init__(self, *replies):
        self.calls = []
        self.replies = iter(replies)

    async def ask(self, request_id, system, user, *, max_tokens):
        self.calls.append((request_id, system, user, max_tokens))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return {"text": reply}


async def run_one(gateway, task, required=SLOTS):
    return await review_one(gateway, task, required=required, request_id="synthetic-id")


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_contract_must_be_external_and_complete(self):
        gateway = FakeGateway()
        task = synthetic()
        task["required"] = ["clock"]
        with self.assertRaises(TypeError):
            await review_one(gateway, task, request_id="synthetic-id")
        for required in (None, frozenset(), "clock", frozenset({""}), frozenset({1})):
            self.assertEqual((await run_one(gateway, task, required))["verdict"], "UNKNOWN")
        for evidence in (
            None,
            {},
            {"clock": "present"},
            {"clock": "present", "receipt": " "},
            {"clock": "present", "receipt": 42},
        ):
            task["evidence"] = evidence
            task["answer"] = "2小时等于17分钟。"
            decision = await run_one(gateway, task)
            self.assertEqual(
                decision,
                {"verdict": "UNKNOWN", "reason": "MISSING_EVIDENCE", "calls": 0, "ballots": {}},
            )
        self.assertFalse(gateway.calls)

    async def test_local_veto_precedes_any_model(self):
        gateway = FakeGateway()
        for answer, reason in [("", "NO_ANSWER"), ("2小时等于17分钟。", "QUANTITY_CONFLICT")]:
            task = dict(synthetic(), answer=answer)
            self.assertEqual(preflight_review(task, SLOTS), ("FAIL", reason))
            self.assertEqual(review(task, SLOTS, "PASS", "PASS"), ("FAIL", reason))
            self.assertEqual((await run_one(gateway, task))["verdict"], "FAIL")
        self.assertFalse(gateway.calls)

    async def test_both_prompts_checked_before_first_call(self):
        gateway = FakeGateway()
        for change in (
            {"prompt": None},
            {"obligation": " "},
            {"answer": "甲。" * 65},
            {"prompt": "长" * 1700},
        ):
            decision = await run_one(gateway, dict(synthetic(), **change))
            self.assertEqual(decision["verdict"], "UNKNOWN")
            self.assertIn(decision["reason"], ("PROMPT_TOO_LARGE", "INVALID_ASSESSMENT"))
        self.assertFalse(gateway.calls)

    async def test_agreement_including_abstention(self):
        for label in ("PASS", "FAIL", "UNKNOWN"):
            gateway = FakeGateway(label, atomic(label))
            decision = await run_one(gateway, synthetic())
            self.assertEqual(decision["verdict"], label)
            self.assertEqual(decision["reason"], "AGREEMENT")
            self.assertEqual(decision["calls"], 2)
            self.assertEqual([c[1] for c in gateway.calls], [DIRECT, ATOMIC])

    async def test_only_valid_disagreement_uses_third_blind_ballot(self):
        for first, second, third, expected in [
            ("PASS", "FAIL", "FAIL", "FAIL"),
            ("FAIL", "PASS", "PASS", "PASS"),
            ("PASS", "FAIL", "UNKNOWN", "UNKNOWN"),
            ("UNKNOWN", "PASS", "FAIL", "UNKNOWN"),
        ]:
            gateway = FakeGateway(first, atomic(second), third)
            decision = await run_one(gateway, synthetic())
            self.assertEqual(decision["verdict"], expected)
            self.assertEqual(decision["calls"], 3)
            self.assertEqual(len({c[0] for c in gateway.calls}), 3)
            self.assertEqual(gateway.calls[2][1:], (ARBITER, gateway.calls[0][2], 128))

    async def test_invalid_vote_does_not_act_like_abstention(self):
        for replies in [
            ("bad-vote", atomic("PASS")),
            ("PASS", '{"covers":true,"claims":[]}'),
            ("PASS", atomic("FAIL"), "bad-vote"),
        ]:
            gateway = FakeGateway(*replies)
            decision = await run_one(gateway, synthetic())
            self.assertEqual(decision["verdict"], "UNKNOWN")
            self.assertEqual(decision["reason"], "INVALID_BALLOT")
            self.assertEqual(len(gateway.calls), len(replies))
            self.assertNotIn("bad-vote", json.dumps(decision))

    async def test_snapshot_and_content_free_output(self):
        task = synthetic()
        task["expected"] = task["evidence"]["extra"] = "excluded-marker"

        class MutatingGateway(FakeGateway):
            async def ask(self, *args, **kwargs):
                task["evidence"].clear()
                task["answer"] = "changed-marker"
                return await super().ask(*args, **kwargs)

        gateway = MutatingGateway("FAIL", atomic("PASS"), "PASS")
        decision = await run_one(gateway, task)
        self.assertEqual(decision["verdict"], "PASS")
        for key, _, user, _ in gateway.calls:
            self.assertNotIn("synthetic-id", key)
            self.assertNotIn("excluded-marker", user)
            self.assertEqual(json.loads(user)["answer"], synthetic()["answer"])
        self.assertTrue(json.dumps(decision, ensure_ascii=False).isascii())
        again = FakeGateway("PASS", atomic("PASS"))
        await run_one(again, dict(synthetic(), prompt="different"))
        self.assertEqual([c[0] for c in gateway.calls[:2]], [c[0] for c in again.calls])

    async def test_dispatch_failure_stops_without_retry(self):
        gateway = FakeGateway(RuntimeError("private-body"))
        with self.assertRaisesRegex(RuntimeError, "^Review dispatch failed$"):
            await run_one(gateway, synthetic())
        self.assertEqual(len(gateway.calls), 1)
