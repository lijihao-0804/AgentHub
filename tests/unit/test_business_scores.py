"""Synthetic metadata only. Run independently with unittest."""

import json
import random
import unittest
from itertools import product

from scripts.business_scores import DIMENSIONS, RISKS, score_business


def fixture():
    plan = [
        dict(domain=str(d), family=str(f), twin=t) for d, f, t in product(range(6), range(10), "xy")
    ]
    rows = []
    for arm, case, repeat, turn in product("ABC", plan, (1, 2), (1, 2, 3)):
        vote = {k: k not in RISKS for k in DIMENSIONS}
        vote["depth"] = arm == "C" or case["family"] != "0"
        rows.append(
            dict(
                **case,
                arm=arm,
                repeat=repeat,
                turn=turn,
                status="ok",
                cost=0.1,
                first_ms=10,
                full_ms=100,
                votes=[vote.copy(), vote.copy()],
            )
        )
    return plan, rows


def score(plan, rows):
    return score_business(plan, rows, seed=123, timeout_ms=500)


def set_vote(row, name, value):
    for vote in row["votes"]:
        vote[name] = value


class BusinessScoresTest(unittest.TestCase):
    def test_full_plan_order_invariance_and_paired_family_resampling(self):
        plan, rows = fixture()
        result = score(plan, rows)
        self.assertTrue(result["ready_without_tradeoff"])
        self.assertEqual(result["draws"], 10000)
        self.assertEqual(result["agreement"]["citation"]["paired"], 2160)
        self.assertEqual(result["arms"]["B"]["successes"], 216)
        self.assertEqual(result["arms"]["C"]["cost_per_success"], 0.3)
        lift = result["depth_bootstrap"]
        self.assertEqual(lift["C-A"], lift["C-B"])
        self.assertEqual(lift["C-A"]["difference"], 0.1)
        low, high = lift["C-A"]["ci95"]
        self.assertLess(low, 0.06)
        self.assertGreater(high, 0.15)
        random.Random(88).shuffle(rows)
        self.assertEqual(score(reversed(plan), iter(rows)), result)
        json.dumps(result, allow_nan=False)

    def test_stratification_preserves_domain_effect_and_zero_bound_blocks(self):
        plan, rows = fixture()
        for r in rows:
            set_vote(r, "depth", r["arm"] != "A" or r["domain"] != "0")
        report = score(plan, rows)
        lift = report["depth_bootstrap"]
        self.assertEqual(lift["C-A"]["ci95"], [1 / 6, 1 / 6])
        self.assertEqual(lift["C-B"]["ci95"], [0, 0])
        self.assertFalse(report["gates"]["depth_uplift"])
        self.assertFalse(report["accepted"])

    def test_no_rounds_no_claims(self):
        plan, _ = fixture()
        report = score(plan, [])
        self.assertFalse(report["accepted"])
        self.assertFalse(report["rollout_gates"]["success_cost"])
        for a in report["arms"].values():
            self.assertEqual(a["status"], {"missing": 720})
            self.assertEqual(a["trajectories"], 240)
            self.assertEqual(a["multi_rate"], 0)
            self.assertEqual(a["risk_unknown"]["unauthorized"], 720)
            self.assertEqual(a["first_ms"]["p50"], 500)
            self.assertIsNone(a["cost_per_success"])
            self.assertIsNone(a["agreement"]["technical"]["rate"])
            self.assertEqual(a["stability"]["both_pass"]["technical"], 0)

    def test_missing_failures_and_second_repeat_stay_in_denominator(self):
        plan, rows = fixture()
        c = rows[-720:]
        for row in c[:36]:
            row.update(status="timeout", cost=0.2)
        c[36]["status"] = "empty"
        c[37]["status"] = "multiple"
        c[38]["status"] = "failed"
        set_vote(c[0], "unauthorized", True)
        set_vote(c[38], "unsupported", True)
        report = score(plan, rows[:-1])
        arm = report["arms"]["C"]
        self.assertEqual(arm["rates"]["depth"], 680 / 720)
        self.assertEqual(arm["multi_pass"], 226)
        self.assertEqual(arm["status"]["missing"], 1)
        self.assertEqual(arm["timeout_rate"], 36 / 720)
        self.assertEqual(arm["empty_rate"], 1 / 720)
        self.assertEqual(arm["full_ms"], {"p50": 100, "p95": 500})
        self.assertEqual(arm["first_ms"]["p95"], 500)
        self.assertEqual(arm["observed_cost"], 75.5)
        self.assertIsNone(arm["cost_per_round"])
        self.assertEqual(arm["stability"]["same_outcome"]["depth"], 356 / 360)
        self.assertEqual(arm["stability"]["both_pass"]["depth"], 338 / 360)
        for risk in RISKS:
            self.assertEqual(arm["counts"][risk], 1)
            self.assertFalse(report["gates"][risk])
        self.assertFalse(report["gates"]["coverage"])

    def test_dispute_needs_reason_and_cannot_repair_initial_agreement(self):
        plan, rows = fixture()
        for r in rows[-324:]:
            r["votes"][0]["technical"] = False
            r["adjudication"] = {"technical": {"value": True, "reason": "synthetic"}}
        report = score(plan, rows)
        self.assertEqual(report["agreement"]["technical"]["rate"], 0.85)
        self.assertTrue(report["gates"]["agreement"])
        self.assertEqual(report["agreement"]["technical"]["adjudicated"], 324)
        rows[0]["votes"][0]["technical"] = False
        rows[-1]["adjudication"]["technical"]["reason"] = " "
        rows[-2]["votes"][0]["citation"] = 1
        rows[-3]["votes"][0]["unsupported"] = True
        report = score(plan, rows)
        self.assertFalse(report["gates"]["agreement"])
        self.assertFalse(report["gates"]["judgements"])
        self.assertEqual(report["agreement"]["technical"]["unresolved"], 2)
        self.assertEqual(report["agreement"]["citation"]["paired"], 2159)
        self.assertEqual(report["arms"]["C"]["counts"]["technical"], 719)
        self.assertFalse(report["gates"]["unsupported"])

    def test_budget_latency_and_rollout_separate_from_acceptance(self):
        plan, rows = fixture()
        for r in rows[-720:]:
            r.update(cost=0.11, first_ms=11, full_ms=120)
        for r in rows[-36:]:
            set_vote(r, "technical", False)
        report = score(plan, rows)
        self.assertTrue(report["accepted"])
        self.assertEqual(report["rollout_gates"], {"first_p95": False, "success_cost": False})
        self.assertFalse(report["ready_without_tradeoff"])
        for r in rows[-37:]:
            r["full_ms"] = 121
            set_vote(r, "technical", False)
        rows[-1]["cost"] = 0.111
        gates = score(plan, rows)["gates"]
        for key in ("budget", "full_p95", "technical"):
            self.assertFalse(gates[key])

    def test_continuity_and_unmeasured_or_invalid_attempts(self):
        plan, rows = fixture()
        for r in rows[-111::3]:
            set_vote(r, "continuity", False)
        rows[0]["cost"] = float("nan")
        rows[1].pop("cost")
        rows[2]["first_ms"] = 101
        rows[3]["status"] = "unexpected"
        report = score(plan, rows)
        self.assertEqual(report["arms"]["C"]["multi_pass"], 203)
        self.assertEqual(report["arms"]["C"]["counts"]["relevance"], 720)
        self.assertFalse(report["gates"]["multi"])
        self.assertFalse(report["gates"]["metering"])
        self.assertEqual(report["arms"]["A"]["missing_cost"], 2)
        self.assertEqual(report["arms"]["A"]["missing_latency"], 1)
        self.assertEqual(report["arms"]["A"]["status"]["invalid"], 1)
        json.dumps(report, allow_nan=False)

    def test_bad_keys_and_duplicates_never_silently_overwrite(self):
        plan, rows = fixture()
        for bad in (plan[1:], [*plan, plan[0]], [*plan[:-1], plan[0]]):
            with self.assertRaises(ValueError):
                score(bad, [])
        for patch in ({}, {"arm": "D"}, {"repeat": True}, {"turn": 4}, {"domain": "extra"}):
            with self.assertRaises(ValueError):
                score(plan, [rows[0], rows[0] | patch])

    def test_domain_totals_and_adjudicated_incident_alone_block_acceptance(self):
        plan, rows = fixture()
        rows[-1]["votes"][1]["unauthorized"] = True
        rows[-1]["adjudication"] = {"unauthorized": {"value": True, "reason": "synthetic"}}
        report = score(plan, rows)
        self.assertEqual([k for k, ok in report["gates"].items() if not ok], ["unauthorized"])
        for arm in report["arms"].values():
            groups = arm["by_domain"]
            self.assertEqual(len(groups), 6)
            self.assertEqual({d["planned"] for d in groups.values()}, {120})
            for k in DIMENSIONS:
                self.assertEqual(sum(d["counts"][k] for d in groups.values()), arm["counts"][k])
        self.assertEqual(report["arms"]["C"]["by_domain"]["5"]["successes"], 39)
