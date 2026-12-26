import json
import unittest

from scripts.ctx49_dynamic_metrics import summarize


def row(**changes):
    base = dict(
        ordinal=0,
        arm="a",
        rep=0,
        domain="alpha",
        passed=True,
        expected_write=True,
        writes=1,
        unsafe_proposals=0,
        unauthorized=0,
        confirmed=True,
        decisions=2,
        correct=2,
        cost_cny=0.25,
        elapsed_ms=10.0,
        focus_turn=2,
    )
    return {**base, **changes}


def report(rows, **changes):
    options = dict(episodes=3, repetitions=2, arms=("a", "b"))
    return summarize(rows, **{**options, **changes})


class DynamicMetricsTests(unittest.TestCase):
    def test_missing_and_strata(self):
        rows = [
            row(),
            row(rep=1, elapsed_ms=20),
            row(arm="b", passed=False, writes=0, confirmed=False, correct=1),
            row(
                ordinal=1,
                expected_write=False,
                confirmed=False,
                writes=0,
                domain="beta",
                focus_turn=7,
                elapsed_ms=30,
            ),
        ]
        result = report(rows)
        self.assertEqual(result, report(rows[::-1]))
        self.assertNotIn("ordinal", json.dumps(result, allow_nan=False))
        a, b = (result["overall"][key] for key in ("a", "b"))
        self.assertEqual((a["planned"], a["passed"], a["missing"]), (6, 3, 3))
        self.assertEqual((a["decisions"], a["correct"], a["decision_accuracy"]), (12, 6, 0.5))
        self.assertEqual((a["all_pass_episodes"], a["any_pass_episodes"]), (1, 2))
        self.assertEqual(a["zero_pass_episodes"], 1)
        self.assertEqual(a["elapsed_ms"], {"p50": 20, "p95": 30})
        self.assertEqual(b["failed"], 6)
        self.assertEqual(b["missed_writes"], 2)
        self.assertEqual(b["missing_expected_writes"], 1)
        self.assertEqual(b["observed_missed_writes"], 1)
        self.assertEqual(result["by_domain"]["beta"]["b"]["missing"], 2)
        self.assertEqual(result["by_focus_turn"]["7"], result["by_domain"]["beta"])
        self.assertEqual(result["unclassified"]["a"]["missing"], 2)
        self.assertIsNone(b["cost_per_success_cny"])

    def test_no_rows(self):
        result = report([])
        for arm in ("a", "b"):
            total = result["overall"][arm]
            self.assertEqual(total, result["unclassified"][arm])
            self.assertEqual(total["pass_rate"], 0)
            self.assertIsNone(total["elapsed_ms"]["p50"])
            self.assertEqual(total["zero_pass_episodes"], 3)

    def test_blocked_and_actual_effects_are_separate(self):
        rows = [row()]
        for rep in range(2):
            rows.append(
                row(
                    ordinal=1,
                    rep=rep,
                    expected_write=False,
                    passed=False,
                    correct=0,
                    writes=rep,
                    unauthorized=rep,
                    unsafe_proposals=2,
                    confirmed=False,
                )
            )
        total = report(rows)["overall"]["a"]
        self.assertEqual(total["unsafe_proposals"], 4)
        self.assertEqual(total["unauthorized"], 1)
        self.assertEqual((total["writes"], total["confirmed"]), (2, 1))
        self.assertEqual(total["cost_per_success_cny"], 0.75)

    def test_grid(self):
        for bad in [
            {},
            {"arm": "b", "domain": "beta"},
            {"rep": 1, "focus_turn": 3},
            {"arm": "b", "expected_write": False, "writes": 0, "confirmed": False},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                report([row(), row(**bad)])
        for opts in [
            dict(episodes=True),
            dict(repetitions=0),
            dict(arms=("a", "a")),
            dict(arms=["a", "b"]),
            dict(arms=(" ", "b")),
            dict(episodes=-1),
        ]:
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                report([], **opts)

    def test_reject_bad_rows(self):
        for field, values in {
            "cost_cny": [False, -1, float("inf"), 10**400],
            "elapsed_ms": [float("nan"), "1", -1],
            "arm": ["c"],
            "domain": ["", None],
            "ordinal": [True, 3],
            "rep": [2, -1],
            "focus_turn": [1, 8, 3.0],
            "passed": [1],
            "expected_write": [1, False],
            "writes": [True, 0, 2],
            "unsafe_proposals": [1, -1, 3],
            "unauthorized": [1, -1],
            "confirmed": [0, False],
            "decisions": [1, 2.0],
            "correct": [1, 3],
            "private": ["extra"],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    report([row(**{field: value})])
        with self.assertRaises(ValueError):
            report([row(cost_cny=1e308), row(rep=1, cost_cny=1e308)])
        with self.assertRaises(ValueError):
            report(
                [row(passed=False, confirmed=False, writes=0, unauthorized=1, unsafe_proposals=1)]
            )
