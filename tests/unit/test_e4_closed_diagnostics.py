"""Synthetic, in-memory cases only."""

import json
import unittest

from packages.evaluation.closed_diagnostics import diagnose_closed
from packages.evaluation.closed_tasks import score_closed


class ClosedDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.facts = {
            "decision": "answer",
            "values": {"隐私🔑": 1, "留空": None},
            "unit": "枚",
            "status": "合成",
            "conclusion": "é",
        }
        self.gold = {
            "expected": self.facts,
            "evidence_sets": [["私甲", "私乙"], ["另丙"]],
            "forbidden_decisions": ["refuse"],
        }

    def response(self, **changes):
        return json.dumps(
            {**self.facts, "evidence_ids": ["私乙", "私甲"], **changes}, ensure_ascii=False
        )

    def check_result(self, raw, mismatches, evidence):
        self.assertEqual(
            diagnose_closed(raw, self.gold),
            {"version": "field-v1", "mismatches": mismatches, "evidence": evidence},
        )
        score = score_closed(raw, self.gold)
        self.assertEqual(score["evidence_correct"], evidence == "match")
        self.assertEqual(score["verdict"] == "PASS", not mismatches and evidence == "match")

    def test_exact_unicode_and_alternatives(self):
        self.check_result(self.response(), [], "match")
        self.check_result(json.dumps(json.loads(self.response())), [], "match")
        self.check_result(self.response(evidence_ids=["另丙"]), [], "match")
        self.check_result(self.response(conclusion="e\u0301"), ["conclusion"], "match")

    def test_fixed_order_and_no_input_echo_even_for_forbidden_decision(self):
        raw = self.response(
            conclusion="私密正文",
            status="",
            unit="私有单位",
            values={"隐私🔑": None, "留空": 987654321},
            decision="refuse",
            evidence_ids=["私甲", "隐蔽编号"],
            **{"任意键": {"子键": "正文"}},
        )
        self.check_result(
            raw, ["decision", "values", "unit", "status", "conclusion", "shape"], "mixed"
        )

    def test_evidence_independent_of_fact_mismatch(self):
        for ids, label in [
            ([], "missing"),
            (["私甲"], "missing"),
            (["私甲", "私乙", "另丙"], "extra"),
            (["另丙", "未知"], "extra"),
            (["未知"], "mixed"),
            (["私甲", "未知"], "mixed"),
        ]:
            with self.subTest(label=label):
                self.check_result(self.response(evidence_ids=ids), [], label)
                self.check_result(self.response(unit="错", evidence_ids=ids), ["unit"], label)

    def test_missing_precedes_extra_but_match_precedes_both(self):
        self.gold["evidence_sets"] = [["甲"], ["甲", "乙", "丙"]]
        self.check_result(self.response(evidence_ids=["甲", "乙"]), [], "missing")
        self.check_result(self.response(evidence_ids=["甲"]), [], "match")

    def test_refusal_with_empty_group_uses_scorer_contract(self):
        self.facts["decision"] = "refuse"
        self.gold.update(evidence_sets=[[]], forbidden_decisions=["answer"])
        self.check_result(self.response(evidence_ids=[]), [], "match")
        self.check_result(self.response(evidence_ids=["另丙"]), [], "extra")

    def test_unparseable_or_non_object(self):
        for raw in ("", " ", "私密正文", "[]", "null", "{}", "1", None, "[" * 2000 + "]" * 2000):
            self.check_result(raw, ["shape"], "invalid")

    def test_duplicate_keys_including_escaped_and_nested(self):
        raw = self.response()
        for prefix, evidence in [
            ('"decision":"refuse",', "match"),
            (r'"\u0075nit":"另一单位",', "match"),
            ('"evidence_ids":["私甲"],', "invalid"),
            ('"values":{},', "match"),
        ]:
            self.check_result("{" + prefix + raw[1:], ["shape"], evidence)
        nested = raw.replace('"隐私🔑": 1', r'"隐私🔑": 1, "隐私\ud83d\udd11": 2')
        self.check_result(nested, ["shape"], "match")

    def test_invalid_facts_never_become_semantic_errors(self):
        for value in (True, 1.0, "1", [], {"隐藏": 3}):
            self.check_result(
                self.response(values={"隐私🔑": value, "留空": None}), ["shape"], "match"
            )
        for changes in (
            {"decision": "未知"},
            {"status": []},
            {"unit": None},
            {"conclusion": False},
            {"values": []},
            {"values": {}},
            {"values": {**self.facts["values"], "额外": 9}},
        ):
            self.check_result(self.response(**changes), ["shape"], "match")
        self.check_result(self.response(values=None, status="不同"), ["status", "shape"], "match")

    def test_missing_keys_and_bad_evidence(self):
        for field in (*self.facts, "evidence_ids"):
            obj = json.loads(self.response())
            del obj[field]
            label = "invalid" if field == "evidence_ids" else "match"
            self.check_result(json.dumps(obj), ["shape"], label)
        for ids in (None, {}, "私甲", ["私甲", "私甲"], [1], [["私甲"]], [{"ID": "私甲"}]):
            self.check_result(self.response(evidence_ids=ids), ["shape"], "invalid")

    def test_invalid_gold_rejected_without_details(self):
        for gold in (
            None,
            {},
            {**self.gold, "expected": {**self.facts, "unit": 2}},
            {**self.gold, "evidence_sets": []},
            {**self.gold, "evidence_sets": [["秘密", "秘密"]]},
            {**self.gold, "forbidden_decisions": None},
        ):
            with self.assertRaisesRegex(ValueError, "^invalid_closed_evidence_gold$"):
                diagnose_closed("", gold)
