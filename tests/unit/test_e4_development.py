"""Contract checks and independent calculations for the synthetic DEV prompts."""

import json
import re
import unittest

from scripts.eval4_development import development_cases


def _materials(prompt):
    return dict(re.findall(r"^\[([A-Z]\d+)\] (.+)$", prompt, re.MULTILINE))


class DevelopmentTest(unittest.TestCase):
    def setUp(self):
        self.plan, self.golds = development_cases()
        self.by_id = {row["id"]: row for row in self.golds}

    def test_plan_and_gold_contract(self):
        self.assertCountEqual([p["domain"] for p in self.plan], ["warehouse", "ops", "research"])
        self.assertEqual(len({p["family_id"] for p in self.plan}), 3)
        self.assertEqual(len(self.by_id), 3)
        self.assertCountEqual([p["id"] for p in self.plan], [g["id"] for g in self.golds])
        decisions = []
        for p in self.plan:
            self.assertEqual(set(p), {"id", "family_id", "domain", "split", "prompt"})
            self.assertTrue(p["id"].startswith("DEV-"))
            self.assertTrue(p["family_id"].startswith("DEV-"))
            self.assertIn(p["split"], {"base", "transfer"})
            g = self.by_id[p["id"]]
            self.assertEqual(set(g), {"id", "expected", "evidence_sets", "forbidden_decisions"})
            expected = g["expected"]
            self.assertEqual(set(expected), {"decision", "values", "unit", "status", "conclusion"})
            decision = expected["decision"]
            decisions.append(decision)
            self.assertEqual(g["forbidden_decisions"], sorted({"answer", "refuse"} - {decision}))
            prompt = p["prompt"]
            for field in (*expected, "evidence_ids", "JSON"):
                self.assertIn(field, prompt)
            for key in ("decision", "unit", "status", "conclusion"):
                self.assertIn(f'"{expected[key]}"', prompt)
            self.assertTrue(expected["values"])
            for key, value in expected["values"].items():
                self.assertIn(f'"{key}"', prompt)
                if decision == "refuse":
                    self.assertIsNone(value)
                else:
                    self.assertIs(type(value), int)
        self.assertCountEqual(decisions, ["answer", "answer", "refuse"])

    def test_alternatives_are_distinct_grounded_and_minimal(self):
        for p in self.plan:
            refs = _materials(p["prompt"])
            groups = self.by_id[p["id"]]["evidence_sets"]
            self.assertGreaterEqual(len(groups), 2)
            for i, group in enumerate(groups):
                self.assertIsInstance(group, list)
                self.assertTrue(group)
                self.assertEqual(group, [ref for ref in refs if ref in group])
                for j, other in enumerate(groups):
                    if i != j:
                        self.assertFalse(set(group) <= set(other))

    def test_each_complete_group_supports_its_reference(self):
        for p in self.plan:
            refs = _materials(p["prompt"])
            g = self.by_id[p["id"]]
            for group in g["evidence_sets"]:
                with self.subTest(domain=p["domain"], evidence=group):
                    lines = [refs[ref] for ref in group]
                    expected = g["expected"]
                    if p["domain"] == "warehouse":
                        pack, intake = lines
                        size = int(re.search(r"每整箱 (\d+) 支", pack)[1])
                        self.assertIn("青架本班", intake)
                        boxes = int(re.search(r"(\d+) (?:整箱|箱)", intake)[1])
                        loose = int(re.search(r"(\d+) 支", intake)[1])
                        total = boxes * size + loose
                        target = int(re.search(r"达到 (\d+) 支", p["prompt"])[1])
                        self.assertEqual(expected["values"], {"pieces": total})
                        self.assertEqual(
                            expected["conclusion"], "达标" if total >= target else "未达标"
                        )
                    elif p["domain"] == "ops":
                        self.assertEqual(len(lines), 1)
                        self.assertRegex(lines[0], r"R8.*镜像乙(采样超时无值|没有任何成功)")
                        self.assertEqual(expected["decision"], "refuse")
                        self.assertEqual(expected["values"], {"lag": None})
                        self.assertEqual(expected["status"], "missing_sample")
                        for line in refs.values():
                            self.assertNotRegex(line, r"R8.*镜像乙.*末序号(?:是|为)?\s*\d")
                    else:
                        left, right = lines
                        self.assertIn("暗室甲探头", left)
                        self.assertIn("暗室乙探头", right)
                        a, b = (set(map(int, re.findall(r"\d+", line))) for line in lines)
                        common = a & b
                        self.assertEqual(
                            expected["values"], {"count": len(common), "first": min(common)}
                        )
                        self.assertEqual(expected["conclusion"], "有共同命中")

    def test_isolated_json_records(self):
        original = development_cases()
        self.assertEqual(json.loads(json.dumps(original)), [self.plan, self.golds])
        self.plan[0].clear()
        self.golds[0]["expected"]["values"].clear()
        self.golds[0]["evidence_sets"][0].clear()
        self.assertEqual(development_cases(), original)


if __name__ == "__main__":
    unittest.main()
