"""Synthetic paired measurements. No datasets, model, network or database."""

import json
import random
import unittest
from copy import deepcopy

from scripts.ctx48_paired import summarize, summarize_bound


def pair(family, case, baseline, candidate, domain="north"):
    return [
        dict(
            domain=domain,
            family=family,
            case=case,
            rep=i,
            arm=arm,
            passed=bit == "1",
            elapsed_ms=i * 10,
            cost_cny=0.25,
        )
        for arm, bits in (("baseline", baseline), ("candidate", candidate))
        for i, bit in enumerate(bits)
    ]


class PairedTest(unittest.TestCase):
    def test_cases_repetitions_and_joint_family_success(self):
        rows = (
            pair("private-family", "private-left", "111", "111")
            + pair("private-family", "private-right", "101", "111")
            + pair("private-other", "private-left", "111", "111")
            + pair("private-third", "private-single", "100", "000")
        )
        before = deepcopy(rows)
        result = summarize(rows)
        self.assertEqual(rows, before)
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["domains"]["north"], result["overall"])
        overall = result["overall"]
        self.assertEqual((overall["families"], overall["cases"], overall["slots"]), (3, 4, 12))
        self.assertEqual(overall["both_all_families"], 1)
        a, b = overall["baseline"], overall["candidate"]
        self.assertEqual(
            (a["passed"], a["all_reps"], a["any_rep"], a["all_families"]), (9, 2, 4, 1)
        )
        self.assertEqual(
            (b["passed"], b["all_reps"], b["any_rep"], b["all_families"]), (9, 3, 3, 2)
        )
        self.assertEqual((overall["gained"], overall["lost"], overall["delta"]), (1, 1, 0))

    def test_entire_families_are_drawn_together(self):
        # Opposed case outcomes cancel inside each family on every draw.
        rows = []
        for family in ("one", "two", "three"):
            rows.extend(pair(family, "a", "000", "111"))
            rows.extend(pair(family, "b", "111", "000"))
        overall = summarize(rows)["overall"]
        self.assertEqual(overall["delta_ci95"], [0, 0])
        self.assertEqual(overall["both_all_families"], 0)

    def test_singleton_strata_keep_slot_weights_and_reps_together(self):
        rows = (
            pair("same", "a", "000", "111")
            + pair("same", "b", "001", "101")
            + pair("same", "a", "111", "000", "south")
        )
        result = summarize(rows)
        self.assertEqual(result["overall"]["families"], 2)
        self.assertAlmostEqual(result["overall"]["delta"], 1 / 9)
        self.assertEqual(result["domains"]["south"]["delta_ci95"], [-1, -1])
        for endpoint in result["overall"]["delta_ci95"]:
            self.assertAlmostEqual(endpoint, 1 / 9)

    def test_opposed_clusters_and_unequal_family_sizes(self):
        rows = (
            pair("one", "a", "000", "111")
            + pair("one", "b", "000", "111")
            + pair("two", "a", "111", "000")
        )
        result = summarize(rows)
        self.assertAlmostEqual(result["overall"]["delta"], 1 / 3)
        self.assertEqual(result["overall"]["delta_ci95"], [-1, 1])
        repeated = summarize(
            pair("one", "a", "0", "1") + pair("one", "b", "0", "1") + pair("two", "a", "1", "0"),
            reps=1,
        )
        self.assertEqual(repeated["overall"]["delta_ci95"], result["overall"]["delta_ci95"])

    def test_reproducible_without_global_rng_or_input_order(self):
        rows = []
        for i in range(15):
            rows.extend(pair(f"g{i}", "a", "000", ("001", "011", "111")[i % 3]))
        state = random.getstate()
        first = summarize(rows)
        self.assertEqual(state, random.getstate())
        random.Random(123).shuffle(rows)
        self.assertEqual(first, summarize(rows))
        lo, hi = first["overall"]["delta_ci95"]
        self.assertLess(lo, first["overall"]["delta"])
        self.assertGreater(hi, first["overall"]["delta"])

    def test_strata_draw_independently_and_repetition_is_not_replication(self):
        # Within each domain one family gains and one loses. The pooled
        # endpoints require independent draws; synchronized draws cancel.
        def sample(reps):
            rows = []
            for domain, sign in (("north", 1), ("south", -1)):
                for name, direction in (("first", sign), ("second", -sign)):
                    a, b = ("0", "1") if direction > 0 else ("1", "0")
                    rows.extend(pair(name, "one", a * reps, b * reps, domain))
            return summarize(rows, reps=reps)["overall"]

        one, many = sample(1), sample(15)
        self.assertEqual(one["delta_ci95"], [-1, 1])
        self.assertEqual(many["delta_ci95"], one["delta_ci95"])
        self.assertEqual(many["slots"], 15 * one["slots"])
        self.assertEqual(many["families"], one["families"])

    def test_balanced_slots_do_not_hide_unequal_completeness(self):
        rows = pair("first", "a", "10", "01") + pair("second", "b", "11", "00")
        result = summarize(rows, reps=2)["overall"]
        self.assertEqual(result["baseline"]["all_reps"], 1)
        self.assertEqual(result["candidate"]["any_rep"], 1)
        self.assertEqual(result["candidate"]["all_reps"], 0)
        self.assertAlmostEqual(result["delta"], -0.5)
        self.assertEqual(result["delta_ci95"], [-1, 0])
        self.assertEqual(result["baseline"]["median_ms"], 5)

    def test_cost_latency_include_failures_and_zero_passes(self):
        rows = pair("one", "a", "000", "100")
        report = summarize(rows)["overall"]
        for arm in ("baseline", "candidate"):
            self.assertEqual(report[arm]["cost_cny"], 0.75)
            self.assertEqual(report[arm]["median_ms"], 10)
            self.assertAlmostEqual(report[arm]["p95_ms"], 19)
        self.assertIsNone(report["baseline"]["cost_per_success_cny"])
        self.assertEqual(report["candidate"]["cost_per_success_cny"], 0.75)
        self.assertAlmostEqual(report["candidate"]["pass_rate"], 1 / 3)
        self.assertEqual(report["baseline"]["any_rep"], 0)

    def test_reject_missing_pairs_missing_reps_duplicate_and_misalignment(self):
        rows = pair("one", "a", "000", "111")
        for data in (
            None,
            [],
            [None],
            rows[:3],
            rows[:-1],
            rows + rows[:1],
            [r for r in rows if r["rep"] != 1],
            rows[1:] + [rows[-1]],
            rows[1:] + [dict(rows[0], domain="other")],
            rows[1:] + [dict(rows[0], case="other")],
        ):
            with self.assertRaises(ValueError):
                summarize(data)
        for reps in (True, 0, -1, 3.0, 2, 4):
            with self.assertRaises(ValueError):
                summarize(rows, reps=reps)

    def test_reject_invalid_fields_without_echo(self):
        rows = pair("one", "private-label", "000", "111")
        for key in rows[0]:
            with self.assertRaises(ValueError):
                summarize([{k: v for k, v in rows[0].items() if k != key}, *rows[1:]])
        invalid_numbers = (True, -1, "1", None, float("nan"), float("inf"), 10**400)
        for key, values in {
            "case": ("", " ", 5),
            "domain": ("\tnorth", None),
            "family": (None, "x\ny"),
            "arm": ("other", None),
            "rep": (False, -1, 1.0, 3),
            "passed": (1, None, "true"),
            "elapsed_ms": invalid_numbers,
            "cost_cny": invalid_numbers,
        }.items():
            for value in values:
                with self.assertRaises(ValueError) as exc:
                    summarize([dict(rows[0], **{key: value}), *rows[1:]])
                self.assertNotIn("private-label", str(exc.exception))


class BoundTest(unittest.TestCase):
    def setUp(self):
        self.binding = "abcdef09" * 8
        self.plan = {
            "binding": self.binding,
            "cases": [
                dict(domain="north", family="shared", case="alpha"),
                dict(domain="north", family="shared", case="beta"),
                dict(domain="south", family="shared", case="alpha"),
            ],
        }
        data = (
            pair("shared", "alpha", "101", "111")
            + pair("shared", "beta", "110", "001")
            + pair("shared", "alpha", "011", "000", "south")
        )
        self.rows = [dict(r, binding=self.binding) for r in data]

    def test_matches_unbound_and_preserves_inputs(self):
        rows = self.rows[::-1]
        before = deepcopy((rows, self.plan))
        result = summarize_bound(rows, plan=self.plan)
        self.assertEqual(result, summarize(rows))
        self.assertEqual((rows, self.plan), before)
        self.assertNotIn(self.binding, json.dumps(result))
        partial = [r for r in rows if r["rep"] < 2]
        self.assertEqual(
            summarize_bound(partial, plan=self.plan, reps=2), summarize(partial, reps=2)
        )

    def test_whole_groups_and_same_length_substitution(self):
        rows = self.rows
        self.assertEqual(summarize(rows[:-6])["overall"]["cases"], 2)
        for bad in (
            rows[:-6],
            rows[12:],
            rows[:-1],
            rows + rows[:1],
            rows[:-6] + rows[:6],
            rows[:-1] + rows[:1],
            rows[:-6] + [dict(r, domain="other") for r in rows[-6:]],
        ):
            with self.assertRaises(ValueError):
                summarize_bound(bad, plan=self.plan)

    def test_no_cross_experiment_even_when_grid_complete(self):
        for count in (1, 6, len(self.rows)):
            rows = [dict(r, binding="f" * 64) for r in self.rows[:count]] + self.rows[count:]
            with self.assertRaises(ValueError) as exc:
                summarize_bound(rows, plan=self.plan)
            self.assertNotIn(self.binding, str(exc.exception))
        rows = deepcopy(self.rows)
        del rows[0]["binding"]
        with self.assertRaises(ValueError):
            summarize_bound(rows, plan=self.plan)

    def test_binding_format_checked_even_if_all_rows_agree(self):
        for bad in (
            None,
            1,
            b"a" * 64,
            "A" * 64,
            "g" * 64,
            "a" * 63,
            "a" * 65,
            self.binding + "\n",
            "０" * 64,
        ):
            with self.assertRaises(ValueError):
                summarize_bound(
                    [dict(r, binding=bad) for r in self.rows], plan=dict(self.plan, binding=bad)
                )

    def test_invalid_plan_and_duplicate_identity(self):
        cases = self.plan["cases"]
        for bad in (
            None,
            [],
            tuple(cases),
            cases + cases[:1],
            [cases[0], cases[0], cases[2]],
            [None],
            [dict(cases[0], case=1)],
            [dict(cases[0], family=" ")],
            [dict(cases[0], extra=True)],
            [{"case": "alpha"}],
        ):
            with self.assertRaises(ValueError):
                summarize_bound(self.rows, plan=dict(self.plan, cases=bad))
        for plan in (None, {}, {"cases": cases}, dict(self.plan, unrelated=1)):
            with self.assertRaises(ValueError):
                summarize_bound(self.rows, plan=plan)

    def test_row_type_drift_and_repetition_contract(self):
        for key, bad in (
            ("domain", 1),
            ("family", []),
            ("case", False),
            ("rep", False),
            ("passed", 1),
            ("binding", self.binding.encode()),
            ("elapsed_ms", True),
            ("cost_cny", "0.25"),
            ("arm", None),
        ):
            with self.assertRaises(ValueError):
                summarize_bound([dict(self.rows[0], **{key: bad}), *self.rows[1:]], plan=self.plan)
        for reps in (False, 3.0, 0, 2, 4):
            with self.assertRaises(ValueError):
                summarize_bound(self.rows, plan=self.plan, reps=reps)
