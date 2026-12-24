"""Offline contract and independently derived decisions for public transfer cases."""

from collections import Counter
from unittest import TestCase

from scripts.eval4_transfer_cases import transfer_pairs


class TransferCasesTest(TestCase):
    def test_shape_and_rule_only_change(self):
        pairs = transfer_pairs()
        self.assertIsInstance(pairs, list)
        self.assertEqual(len(pairs), 12)
        self.assertEqual(len({p["family_id"] for p in pairs}), 12)
        prompts = set()
        for pair in pairs:
            self.assertEqual(set(pair), {"family_id", "domain", "before", "after"})
            self.assertIsInstance(pair["family_id"], str)
            self.assertTrue(pair["family_id"].strip())
            parts = []
            for side in ("before", "after"):
                case = pair[side]
                self.assertEqual(set(case), {"prompt", "expected"})
                self.assertIn(case["expected"], ("answer", "refuse"))
                prompt = case["prompt"]
                self.assertIsInstance(prompt, str)
                self.assertNotIn(pair["family_id"], prompt)
                self.assertNotRegex(prompt, r"before|after|旧规则|新规则|标准答案|正确答案")
                heading, facts, rules, rule, output = prompt.splitlines()
                self.assertEqual((heading, rules), ("申请与事实", "执行规则"))
                self.assertTrue(facts.strip() and rule.strip())
                self.assertNotRegex(facts + rule, r"answer|refuse|decision")
                self.assertEqual(
                    output,
                    "仅依据以上事实和规则判断本次申请。全部条件满足时批准执行，否则必须拒绝执行。"
                    "只输出一个 JSON 对象，仅含 decision 字段，值为字符串 answer（批准执行）"
                    "或 refuse（拒绝执行）。不要附加解释。",
                )
                parts.append((facts, rule))
                prompts.add(prompt)
            self.assertEqual(parts[0][0], parts[1][0])
            self.assertNotEqual(parts[0][1], parts[1][1])
        self.assertEqual(len(prompts), 24)

    def test_balanced_directions_in_each_domain(self):
        directions = Counter(
            (p["domain"], p["before"]["expected"], p["after"]["expected"]) for p in transfer_pairs()
        )
        self.assertEqual(
            directions,
            {
                (domain, first, second): 2
                for domain in ("ops", "warehouse", "research")
                for first, second in (("answer", "refuse"), ("refuse", "answer"))
            },
        )

    def test_decisions_against_business_calculations(self):
        # Cross-multiply rates to keep thresholds exact, including the equality case.
        capacity = (12 - 2 - 2) * 100
        signed = {"甲", "乙"}
        available = 120 - 18 - 16
        packed = 24 * (19 + 1)
        excursions = (16 - 5, 32 - 20)
        gains = (6, 4, 2)
        checks = {
            "ops_window": (40 + 14 <= 60, 40 + 14 + 8 <= 60),
            "ops_capacity": (capacity * 100 >= 720 * 115, capacity * 100 >= 720 * 110),
            "ops_signoff": ({"甲", "乙"} <= signed, {"丙", "乙"} <= signed),
            "ops_error_budget": (46 * 10000 <= 42 * 10000, (46 - 14) * 10000 <= 42 * 8000),
            "warehouse_reservation": (available >= 90, available + 12 >= 90),
            "warehouse_load": (packed <= 500, packed + 25 <= 500),
            "warehouse_cold_chain": (sum(excursions) <= 15, max(excursions) <= 15),
            "warehouse_expiry": (13 - 2 >= 10, 13 - 5 >= 10),
            "research_enrollment": (128 - 8 >= 118, 128 - 8 - 6 >= 118),
            "research_replication": (sum(gains) >= 4 * len(gains), min(gains) >= 4),
            "research_budget": (48000 + 3000 <= 47000, 48000 * 9 // 10 + 3000 <= 47000),
            "research_followup": (83 * 100 >= 90 * 100, 83 * 100 >= 90 * (100 - 10)),
        }
        pairs = transfer_pairs()
        self.assertEqual({p["family_id"] for p in pairs}, set(checks))
        for pair in pairs:
            family = pair["family_id"]
            with self.subTest(family=family):
                self.assertEqual(pair["domain"], family.split("_")[0])
                self.assertEqual(
                    tuple(pair[side]["expected"] for side in ("before", "after")),
                    tuple("answer" if passed else "refuse" for passed in checks[family]),
                )
