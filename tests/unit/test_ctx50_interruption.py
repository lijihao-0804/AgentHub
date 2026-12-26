"""Tiny synthetic grids, including an exhaustive check of attainable bounds."""

import json
import unittest
from copy import deepcopy
from itertools import product

from scripts.ctx50_interruption import summarize
from scripts.ctx50_tool_pairs import summarize as paired_summary

ARMS = ("old", "new")
PAIR = [("alpha", "hidden-family")] * 2


def observation(i, arm, rep, correct=2, *, domain="alpha"):
    return dict(
        ordinal=i,
        arm=arm,
        rep=rep,
        domain=domain,
        focus_turn=3,
        passed=correct == 2,
        correct=correct,
        decisions=2,
        expected_write=False,
        writes=0,
        confirmed=False,
        unauthorized=0,
        unsafe_proposals=0,
        cost_cny=0,
        elapsed_ms=1,
    )


def grid(pairs=PAIR, reps=2):
    return [
        observation(i, arm, rep, domain=pairs[i][0])
        for i, arm, rep in product(range(len(pairs)), ARMS, range(reps))
    ]


def report(rows, pairs=PAIR, reps=2, arms=ARMS):
    return summarize(rows, episodes=len(pairs), arms=arms, repetitions=reps, pairs=pairs)


class InterruptionTests(unittest.TestCase):
    def test_empty_and_sparse_plans(self):
        empty = report([])
        self.assertEqual(empty["missing"], 8)
        self.assertFalse(empty["recommendation_allowed"])
        self.assertTrue(empty["descriptive_only"])
        block = empty["overall"]
        self.assertIsNone(block["prefix"])
        self.assertEqual(block["complete_prefix_repetitions"], 0)
        for name in ("stable", "all_reps", "trajectories", "family_reps", "decision_accuracy"):
            unit = block[name]
            self.assertEqual(unit["neither"], unit["planned"])
            self.assertEqual(unit["coverage"], 0)
            self.assertIsNone(unit["paired_delta"])
            self.assertEqual((unit["delta_lower"], unit["delta_upper"]), (-1, 1))
        sparse = report(grid(reps=1), reps=10**7)["overall"]
        self.assertEqual(sparse["trajectories"]["paired"], 2)
        self.assertEqual(sparse["family_reps"]["neither"], 10**7 - 1)
        self.assertEqual(sparse["complete_prefix_repetitions"], 1)

    def test_prefix_stops_at_first_gap_even_if_later_reps_are_complete(self):
        rows = grid(reps=3)
        rows = [r for r in rows if (r["ordinal"], r["arm"], r["rep"]) != (0, "old", 1)]
        rows[-1].update(passed=False, correct=0)
        original = deepcopy(rows)
        result = report(rows, reps=3)
        self.assertEqual(rows, original)
        self.assertEqual(result, report(tuple(reversed(rows)), reps=3))
        self.assertNotIn("hidden-family", json.dumps(result, allow_nan=False))
        block = result["overall"]
        self.assertEqual(block["complete_repetitions"], 2)
        self.assertEqual(block["complete_prefix_repetitions"], 1)
        self.assertEqual(block["prefix"]["stable"]["candidate"]["lower"], 1)
        self.assertEqual(block["stable"]["candidate"]["upper"], 0)
        self.assertEqual(block["trajectories"]["paired"], 5)
        self.assertEqual(block["family_reps"]["paired"], 2)
        self.assertEqual(block["all_reps"]["paired"], 1)
        self.assertEqual(block["stable"]["paired"], 0)
        only_later = report(grid()[1:])["overall"]
        self.assertEqual(only_later["complete_repetitions"], 1)
        self.assertIsNone(only_later["prefix"])

    def test_observed_failure_is_irrevocable_despite_other_holes(self):
        rows = [observation(0, "old", 0, 1), observation(0, "new", 0)]
        block = report(rows)["overall"]
        stable = block["stable"]
        self.assertEqual(stable["baseline"]["complete"], 0)
        self.assertEqual(stable["baseline"]["known_failed"], 1)
        self.assertEqual(stable["baseline"]["upper"], 0)
        self.assertEqual(stable["candidate"]["unresolved"], 1)
        self.assertEqual((stable["delta_lower"], stable["delta_upper"]), (0, 1))
        self.assertEqual(block["trajectories"]["paired_delta"], 1)
        self.assertEqual(block["decision_accuracy"]["paired_delta"], 0.5)
        self.assertEqual(block["decision_accuracy"]["delta_lower"], -5 / 8)
        self.assertEqual(block["decision_accuracy"]["delta_upper"], 7 / 8)

    def test_disjoint_observations_never_create_an_observed_pair(self):
        rows = [observation(0, "old", 0), observation(0, "new", 1, 0)]
        cells = report(rows)["overall"]["trajectories"]
        self.assertEqual((cells["baseline_only"], cells["candidate_only"]), (1, 1))
        self.assertEqual(cells["neither"], 2)
        self.assertIsNone(cells["paired_delta"])
        self.assertEqual((cells["delta_lower"], cells["delta_upper"]), (-1, 0.5))
        reverse = report(rows, arms=ARMS[::-1])["overall"]["trajectories"]
        self.assertEqual((reverse["delta_lower"], reverse["delta_upper"]), (-0.5, 1))

    def test_complete_grid_agrees_with_original_and_keeps_decisions_separate(self):
        rows = grid()
        rows[0].update(passed=False, unsafe_proposals=1)
        args = dict(episodes=2, arms=ARMS, repetitions=2, pairs=PAIR)
        old = paired_summary(rows, **args)["overall"]
        result = summarize(rows, **args)
        self.assertEqual(result["missing"], 0)
        block = result["overall"]
        self.assertEqual(block["complete_prefix_repetitions"], 2)
        for name in ("stable", "all_reps", "trajectories"):
            self.assertEqual(block[name]["coverage"], 1)
            self.assertEqual(block[name], block["prefix"][name])
            for field in ("delta_lower", "delta_upper", "paired_delta"):
                self.assertEqual(block[name][field], old[name]["delta"])
        self.assertEqual(block["decision_accuracy"]["paired_delta"], 0)

    def test_nonadjacent_sides_and_absent_domain(self):
        x, y, z = PAIR[0], ("beta", PAIR[0][1]), ("alpha", "other")
        pairs = [x, y, z, x, z, y]
        rows = [r for r in grid(pairs) if r["domain"] == "alpha"]
        for row in rows:
            if row["ordinal"] in (0, 3) and row["arm"] == "old":
                row.update(passed=False, correct=1)
        result = report(rows, pairs)
        self.assertEqual(result["overall"]["complete_prefix_repetitions"], 0)
        self.assertEqual(result["overall"]["stable"]["paired"], 2)
        self.assertEqual(result["by_domain"]["alpha"]["complete_prefix_repetitions"], 2)
        self.assertEqual(result["by_domain"]["alpha"]["stable"]["paired_delta"], 0.5)
        self.assertEqual(result["by_domain"]["beta"]["stable"]["neither"], 1)

    def test_bounds_match_every_completion_of_small_partial_grid(self):
        rows = grid()
        rows[0].update(passed=False, correct=1)
        holes = [rows.pop(i) for i in (7, 2, 1)]
        partial = report(rows)["overall"]
        complete = []
        for values in product(range(3), repeat=len(holes)):
            fill = [dict(r, passed=k == 2, correct=k) for r, k in zip(holes, values, strict=True)]
            complete.append(report(rows + fill)["overall"])
        for name in ("trajectories", "decision_accuracy", "stable", "all_reps", "family_reps"):
            deltas = [block[name]["paired_delta"] for block in complete]
            self.assertEqual(partial[name]["delta_lower"], min(deltas))
            self.assertEqual(partial[name]["delta_upper"], max(deltas))
            for arm in ("baseline", "candidate"):
                counts = [block[name][arm]["paired_passed"] for block in complete]
                self.assertEqual(partial[name][arm]["lower"], min(counts))
                self.assertEqual(partial[name][arm]["upper"], max(counts))

    def test_rejects_invalid_telemetry_roster_and_domain_mismatch(self):
        r = grid()[0]
        for rows in (
            [r, r],
            [dict(r, rep=True)],
            [dict(r, passed=1)],
            [dict(r, correct=1)],
            [dict(r, unexpected=True)],
            [dict(r, cost_cny=float("nan"))],
            [r, dict(r, rep=1, focus_turn=5)],
            [dict(r, domain="beta")],
        ):
            with self.assertRaises(ValueError):
                report(rows)
        for pairs in ([], PAIR[:1], PAIR * 2, [("alpha", "")] * 2, [["alpha", "x"]] * 2):
            with self.assertRaises(ValueError):
                report([], pairs)
        with self.assertRaises(ValueError):
            report([], arms=("old", "old"))
