import json
import unittest
from itertools import product

from scripts.ctx49_pairs import audit


def _rows(domain="alpha", family="internal-marker"):
    return [
        dict(domain=domain, family=family, arm=arm, rep=rep, side=side, passed=True, complete=True)
        for arm, rep, side in product(("baseline", "candidate"), range(3), ("a", "b"))
    ]


class CounterfactualTests(unittest.TestCase):
    def test_same_rep_and_side_rescue_are_distinct(self):
        rows = _rows()
        # Both baseline sides fail at rep 0. Candidate recovers both.
        for i in (0, 1, 2):
            rows[i].update(passed=False, complete=False)
        # At rep 1 side a recovers, but side b fails despite full coverage.
        rows[9].update(passed=False)
        # At rep 2 a previously passing pair loses evidence.
        rows[10].update(passed=False, complete=False)
        block = audit(rows)["overall"]
        self.assertEqual(block["pair_reps"], 3)
        self.assertEqual(block["side_reps"], 6)
        self.assertEqual(block["baseline"]["both_passed"], 1)
        self.assertEqual(block["candidate"]["both_passed"], 1)
        self.assertEqual(block["candidate"]["both_complete"], 2)
        self.assertEqual(block["candidate"]["all_reps_passed"], 0)
        changes = block["transitions"]
        self.assertEqual(changes["incomplete_to_complete"], 2)
        self.assertEqual(changes["rescued"], 1)
        self.assertEqual(changes["not_rescued"], 1)
        self.assertEqual(changes["complete_to_incomplete"], 1)
        self.assertEqual((changes["gained"], changes["lost"]), (1, 1))
        self.assertEqual(block["side_transitions"]["rescued"], 3)
        self.assertEqual(block["side_transitions"]["lost_when_both_complete"], 1)

    def test_domain_local_families_and_stability(self):
        rows = _rows() + _rows("beta") + _rows("beta", "another-marker")
        rows[0]["passed"] = False
        rows[-1]["passed"] = False
        result = audit(rows)
        self.assertEqual(result, audit(rows[::-1]))
        self.assertNotIn("marker", json.dumps(result))
        block = result["overall"]
        self.assertEqual(block["families"], 3)
        self.assertEqual(block["pair_reps"], 9)
        self.assertEqual(block["baseline"]["all_reps_passed"], 2)
        self.assertEqual(block["candidate"]["all_reps_passed"], 2)
        self.assertEqual((block["all_reps_gained"], block["all_reps_lost"]), (1, 1))
        self.assertEqual(result["by_domain"]["alpha"]["all_reps_gained"], 1)
        self.assertEqual(result["by_domain"]["beta"]["all_reps_lost"], 1)
        self.assertEqual(block["transitions"]["gained_when_both_complete"], 1)
        self.assertEqual(block["transitions"]["rescued"], 0)

    def test_reject_partial_duplicate_and_mixed_grids(self):
        rows = _rows()
        for invalid in (
            None,
            [],
            tuple(rows),
            rows[:-1],
            rows + rows[:1],
            rows[:-1] + rows[:1],
            rows + [None],
            rows + [{}],
        ):
            with self.assertRaises(ValueError):
                audit(invalid)
        for field in ("family", "domain"):
            with self.assertRaises(ValueError):
                audit([{**rows[0], field: "other"}, *rows[1:]])

    def test_strict_types_and_evidence(self):
        for key, bad in {
            "family": ["", True, " padded", "bad\nname"],
            "domain": [None, " "],
            "arm": ["other", []],
            "side": ["c", 1],
            "rep": [False, 0.0, -1, 3],
            "passed": [1, None],
            "complete": [False, 1, "true"],
            "extra": ["private"],
        }.items():
            for value in bad:
                rows = _rows()
                rows[0][key] = value
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    audit(rows)
        for key in _rows()[0]:
            rows = _rows()
            del rows[0][key]
            with self.assertRaises(ValueError):
                audit(rows)
