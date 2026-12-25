"""Small synthetic controls. No network or source files needed."""

import unittest

import numpy as np

from scripts.eval41_studentbench import align, counts, measures


class Controls(unittest.TestCase):
    sessions = [("1", "c", "p", "r", "a", "b"), ("2", "c", "p", "s", "b", "a")]
    ratings = [("2", "answer_key_accuracy", "-2"), ("1", "answer_key_accuracy", "1")]

    def test_orientation_and_join(self):
        panel = align(self.sessions, self.ratings)["p", "a", "b"]
        self.assertEqual(panel, {"r": 1, "s": 2})
        self.assertEqual(counts(panel.values())[1:, 0].sum(), 1)

    def test_duplicate_reviewer_and_missing_rating_fail_closed(self):
        repeat = self.sessions[:1] + [("2", "c", "p", "r", "b", "a")]
        with self.assertRaises(ValueError):
            align(repeat, self.ratings)
        with self.assertRaises(ValueError):
            align(self.sessions, self.ratings[:1])

    def test_ties_and_equal_comparison_weights(self):
        cells = counts([1, -2, 0])
        np.testing.assert_allclose(cells[1:], [[0, 1 / 6, 1 / 6], [0, 1 / 6, 1 / 6]])
        self.assertAlmostEqual(cells.sum(), counts([1, -2]).sum())

    def test_whole_group_excluded_with_repeated_copies(self):
        # Each pretest has opposite outcomes at both strengths. Leaving it
        # out yields the wrong strength-specific prediction with certainty.
        first = counts([1, 1]) + counts([-2, 2])
        second = counts([1, -1]) + counts([2, 2])
        out = measures(np.stack([3 * first, second]))
        self.assertAlmostEqual(out["brier_pooled"], 0.25)
        self.assertAlmostEqual(out["brier_by_strength"], 1)
        self.assertAlmostEqual(out["brier_gain"], -0.75)

    def test_all_tie_panels_dilute_coverage_only(self):
        group = counts([1, -2]) + counts([0, 0])
        out = measures(np.stack([group, group]))
        self.assertAlmostEqual(out["directed_coverage"], 0.5)
        self.assertAlmostEqual(out["directed_opposite"], 1)
        self.assertAlmostEqual(out["brier_by_strength"], 0)

    def test_single_vote_or_invalid_strength_cannot_define_a_pair(self):
        for invalid in ([0], [1, True], [2, -3], []):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                counts(invalid)
