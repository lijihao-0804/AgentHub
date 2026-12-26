"""Synthetic paired grids only. No evaluation files or service dependencies."""

import json
import unittest
from copy import deepcopy
from itertools import product
from random import getstate

from scripts.ctx50_tool_pairs import summarize

ARMS = ("old", "new")
PAIR = [("alpha", "internal-marker")] * 2


def grid(pairs=PAIR, reps=2, writes=(0,)):
    return [
        dict(
            ordinal=i,
            domain=pairs[i][0],
            arm=arm,
            rep=rep,
            focus_turn=2,
            expected_write=i in writes,
            passed=True,
            decisions=2,
            correct=2,
            writes=int(i in writes),
            confirmed=i in writes,
            unauthorized=0,
            unsafe_proposals=0,
            elapsed_ms=1,
            cost_cny=0,
        )
        for i, arm, rep in product(range(len(pairs)), ARMS, range(reps))
    ]


def report(rows, pairs=PAIR, **options):
    args = dict(episodes=len(pairs), arms=ARMS, repetitions=2, pairs=pairs)
    return summarize(rows, **{**args, **options})


class ToolPairTests(unittest.TestCase):
    def test_units_and_authorized_writes(self):
        rows = grid()
        # A real write can survive a different decision failure.
        rows[0].update(passed=False, correct=1)
        rows[1].update(passed=False, writes=0, confirmed=False)
        # An unauthorized write is never a successful authorized write.
        rows[2].update(passed=False, unauthorized=1, unsafe_proposals=1)
        rows[6].update(passed=False, unsafe_proposals=1)
        result = report(rows)
        block = result["overall"]
        self.assertEqual(result["by_domain"]["alpha"], block)
        for name, counts in {
            "stable": (1, 0, 0, 0, 0),
            "all_reps": (2, 1, 0, 0, 1),
            "writes": (2, 1, 1, 1, 1),
            "write_trajectories": (2, 0, 1, 1, 0),
            "trajectories": (4, 2, 2, 1, 1),
        }.items():
            fields = ("planned", "baseline_passed", "candidate_passed", "gained", "lost")
            self.assertEqual(tuple(block[name][key] for key in fields), counts, name)
        self.assertEqual(block["write_trajectories"]["delta_ci95"], [0.5, 0.5])
        self.assertEqual(block["trajectories"]["delta_ci95"], [0, 0])

    def test_missing_slots_never_become_observed_wins_or_losses(self):
        rows = grid()
        block = report(rows[1:-1])["overall"]
        self.assertEqual(block["unknown_write_requirement"], 0)
        full = block["trajectories"]
        self.assertEqual((full["baseline_rate"], full["candidate_rate"]), (0.75, 0.75))
        self.assertEqual((full["gained"], full["lost"]), (0, 0))
        self.assertEqual((full["missing_baseline_gains"], full["missing_candidate_losses"]), (1, 1))
        self.assertEqual(block["writes"]["baseline_missing"], 1)
        self.assertEqual(block["writes"]["baseline_rate"], 0.5)
        self.assertEqual(block["all_reps"]["candidate_missing"], 1)
        self.assertEqual(block["stable"]["candidate_rate"], 0)
        self.assertEqual(block["stable"]["baseline_rate"], 0)
        # No candidate observations at all. Baseline still identifies the task.
        block = report([r for r in rows if r["arm"] == "old"])["overall"]
        self.assertEqual(block["writes"]["candidate_missing"], 2)
        self.assertEqual(block["writes"]["delta"], -1)
        self.assertEqual(block["stable"]["missing_candidate_losses"], 1)

    def test_absent_side_and_absent_domain_keep_plan(self):
        pairs = PAIR + [("beta", "internal-marker")] * 2
        result = report(grid(), pairs)
        self.assertEqual(result["overall"]["families"], 2)
        self.assertEqual(result["overall"]["trajectories"]["candidate_rate"], 0.5)
        self.assertEqual(result["by_domain"]["alpha"]["writes"]["candidate_rate"], 1)
        beta = result["by_domain"]["beta"]
        self.assertEqual(beta["stable"]["candidate_missing"], 1)
        self.assertEqual(beta["trajectories"]["planned"], 4)
        self.assertEqual(beta["unknown_write_requirement"], 4)
        self.assertEqual(result["overall"]["writes"]["planned"], 2)
        for block in (beta, result["overall"], report(grid()[:4])["overall"]):
            for name in ("writes", "write_trajectories"):
                for key in ("delta", "delta_ci95", "baseline_rate", "candidate_rate"):
                    self.assertIsNone(block[name][key])
        empty = report([])["overall"]
        self.assertEqual(empty["stable"]["baseline_rate"], 0)
        self.assertEqual(empty["trajectories"]["candidate_missing"], 4)
        no_writes = report(grid(writes=()))["overall"]
        self.assertEqual(no_writes["unknown_write_requirement"], 0)
        self.assertIsNone(no_writes["writes"]["delta_ci95"])

    def test_jointly_absent_repetitions_keep_both_denominators(self):
        block = report(grid(reps=1), repetitions=1000000)["overall"]
        self.assertEqual(block["stable"]["candidate_missing"], 1)
        self.assertEqual(block["all_reps"]["baseline_missing"], 2)
        self.assertEqual(block["trajectories"]["planned"], 2000000)
        for name in ("writes", "write_trajectories"):
            self.assertEqual(block[name]["planned"], 1000000)
            self.assertEqual(block[name]["baseline_missing"], 999999)
            self.assertEqual(block[name]["candidate_rate"], 0.000001)

    def test_whole_families_fixed_domain_weights_and_nonadjacent_sides(self):
        # Two alpha families gain, one beta family regresses. Alpha has
        # three write sides, beta one. No within-domain effect variation.
        x, y, z = ("alpha", "x"), ("alpha", "y"), ("beta", "x")
        pairs = [x, y, z, y, z, x]
        rows = grid(pairs, writes=(0, 1, 2, 5))
        for r in rows:
            if (r["domain"] == "alpha") == (r["arm"] == "old"):
                r.update(passed=False, confirmed=False, writes=0)
        block = report(rows, pairs)["overall"]
        self.assertEqual(block["families"], 3)
        self.assertEqual((block["stable"]["gained"], block["stable"]["lost"]), (2, 1))
        for name in ("stable", "all_reps", "trajectories"):
            self.assertEqual(block[name]["delta"], 1 / 3)
            self.assertEqual(block[name]["delta_ci95"], [1 / 3, 1 / 3])
        self.assertEqual(block["writes"]["delta_ci95"], [0.5, 0.5])
        reverse = report(rows, pairs, arms=ARMS[::-1])["overall"]
        self.assertEqual(reverse["stable"]["delta"], -1 / 3)
        self.assertEqual(reverse["writes"]["delta_ci95"], [-0.5, -0.5])

    def test_joint_resampling_of_sides_repetitions_and_arms(self):
        x, y = PAIR[0], ("alpha", "other")
        pairs = [x, y, x, y]
        rows = grid(pairs, reps=5, writes=(0, 1))
        for r in rows:
            if (r["ordinal"] % 2 == 0) == (r["arm"] == "old"):
                r.update(passed=False, confirmed=False, writes=0)
        saved, state = deepcopy(rows), getstate()
        result = report(rows, pairs, repetitions=5)
        self.assertEqual(state, getstate())
        self.assertEqual(rows, saved)
        self.assertEqual(result, report(tuple(reversed(rows)), tuple(pairs), repetitions=5))
        encoded = json.dumps(result, allow_nan=False)
        self.assertNotIn("internal-marker", encoded)
        self.assertNotIn("ordinal", encoded)
        # The two family effects are +1, -1. Each extreme has mass 1/4.
        for name in ("stable", "trajectories", "writes"):
            metric = result["overall"][name]
            self.assertEqual(metric["delta"], 0)
            self.assertEqual(metric["delta_ci95"], [-1, 1])
        # Arms now identical, still heterogeneous across families.
        rows = grid(pairs, reps=5, writes=(0, 1))
        for r in rows:
            r.update(passed=bool(r["ordinal"] % 2))
        same = report(rows, pairs, repetitions=5)["overall"]
        self.assertEqual(same["stable"]["delta_ci95"], [0, 0])

    def test_roster_and_telemetry_validation(self):
        for pairs in (
            None,
            [],
            PAIR[:1],
            PAIR * 2,
            [PAIR[0], ("alpha", "other")],
            [("beta", "x")] * 2,
            [("alpha", "")] * 2,
            [("alpha", True)] * 2,
            [("alpha", " x")] * 2,
            [("a\nb", "x")] * 2,
            ["ab"] * 2,
            [("alpha", "x", "y")] * 2,
            [("alpha",)] * 2,
        ):
            with self.subTest(pairs=pairs), self.assertRaises(ValueError):
                summarize(grid(), pairs=pairs, episodes=2, arms=ARMS, repetitions=2)
        with self.assertRaises(ValueError):
            report([], PAIR * 2)
        rows = grid()
        for changes in (
            {"ordinal": True},
            {"domain": "elsewhere"},
            {"extra": 1},
            {"rep": 2},
            {"correct": 1},
            {"elapsed_ms": float("nan")},
            {"expected_write": False, "writes": 0, "confirmed": False},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                report([{**rows[0], **changes}, *rows[1:]])
        with self.assertRaises(ValueError):
            report(rows + rows[:1])


if __name__ == "__main__":
    unittest.main()
