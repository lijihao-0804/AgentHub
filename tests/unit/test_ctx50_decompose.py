"""Synthetic CTX50 telemetry, independent of any run or evaluation corpus."""

import json
import unittest
from copy import deepcopy
from itertools import product

from scripts.ctx50_decompose import summarize


def grid(domain="alpha", family="family-marker", start=10001):
    return [
        dict(
            domain=domain,
            family=family,
            ordinal=ordinal,
            rep=rep,
            arm=arm,
            raw_passed=True,
            passed=True,
            changed_refs=False,
            complete=True,
            evidence_only=False,
            unsupported=False,
            same_wire=True,
            ignored="secret-marker",
        )
        for ordinal, rep, arm in product((start, start + 7), range(3), ("baseline", "candidate"))
    ]


def fail(row, **changes):
    row.update(raw_passed=False, passed=False, **changes)


class DecomposeTests(unittest.TestCase):
    def test_net_identity_and_opposite_flips_with_identical_inputs(self):
        rows = grid()
        # Raw candidate loss becomes a gain after both arms change references.
        rows[0].update(passed=False, changed_refs=True, evidence_only=True)
        rows[1].update(raw_passed=False, changed_refs=True)
        # A second candidate repair turns a double failure into a gain.
        fail(rows[2], unsupported=True)
        rows[3].update(raw_passed=False, changed_refs=True)
        # Edits with no change in correctness must not count as repairs.
        fail(rows[4], changed_refs=True, evidence_only=True)
        rows[5].update(changed_refs=True)
        result = summarize(rows)
        block = result["overall"]
        self.assertEqual(result["by_wire"]["same_wire"], block)
        self.assertEqual(result["by_wire"]["changed_wire"]["pairs"], 0)
        self.assertEqual((block["raw"]["lost"], block["raw"]["gained"]), (1, 1))
        self.assertEqual(block["raw"]["net"], 0)
        self.assertEqual(block["bound"]["net"], 3)
        self.assertEqual(block["raw_to_bound"]["lost"]["gained"], 1)
        self.assertEqual(block["raw_to_bound"]["neither"]["gained"], 1)
        self.assertEqual(block["raw_to_bound"]["gained"]["gained"], 1)
        self.assertEqual(block["binding"]["candidate"]["net"], 2)
        self.assertEqual(block["binding"]["baseline"]["net"], -1)
        errors = block["binding"]["baseline"]["by_failure"]
        self.assertEqual(errors["complete_evidence_only"]["lost"], 1)
        self.assertEqual(block["binding_net"], 3)
        self.assertEqual(block["binding"]["baseline"]["edited_still_failed"], 1)
        self.assertEqual(block["binding"]["candidate"]["edited_still_passed"], 1)
        self.assertEqual(block["changed_refs"]["net"], 1)

    def test_delivery_and_citation_failure_partition(self):
        rows = grid()
        for row in rows[:6]:
            row.update(same_wire=False)
        fail(rows[0], complete=False, evidence_only=True)
        fail(rows[3], complete=False)
        fail(rows[4], complete=False)
        fail(rows[5], unsupported=True)  # Delivery improved but still failed.
        fail(rows[6], evidence_only=True)
        fail(rows[9], evidence_only=True, unsupported=True)
        fail(rows[10], unsupported=True)
        result = summarize(rows)
        changed = result["by_wire"]["changed_wire"]
        same = result["by_wire"]["same_wire"]
        self.assertEqual((changed["pairs"], same["pairs"]), (3, 3))
        self.assertEqual(changed["delivery"]["gained"], 2)
        self.assertEqual(changed["delivery"]["lost"], 1)
        self.assertEqual(changed["delivery"]["net"], 1)
        self.assertEqual(
            changed["bound"]["by_failure"]["incomplete"], {"gained": 1, "lost": 1, "net": 0}
        )
        self.assertEqual(same["delivery"]["both"], 3)
        reasons = same["bound"]["by_failure"]
        self.assertEqual(reasons["complete_evidence_only"]["net"], 1)
        self.assertEqual(reasons["complete_unsupported"]["net"], 1)
        self.assertEqual(reasons["complete_both_flags"]["net"], -1)
        self.assertEqual(result["overall"]["unsupported"]["net"], 1)
        self.assertEqual(result["overall"]["evidence_only"]["net"], -1)
        for block in (changed, same, result["overall"]):
            for stage in ("raw", "bound"):
                counts = block[stage]
                for name in ("gained", "lost", "net"):
                    self.assertEqual(
                        sum(d[name] for d in counts["by_failure"].values()), counts[name]
                    )
            self.assertEqual(block["raw"]["net"] + block["binding_net"], block["bound"]["net"])

    def test_all_sixteen_joint_outcomes_in_each_wire_stratum(self):
        rows = []
        outcomes = list(product((False, True), repeat=4)) + [(True,) * 4] * 2
        for same in (False, True):
            group = []
            for i in range(3):
                group.extend(
                    grid("alpha" if i == 0 else "beta", str(i + 3 * same), len(rows) + i * 10)
                )
            for i, (old_raw, new_raw, old_bound, new_bound) in enumerate(outcomes):
                for row, raw, bound in (
                    (group[2 * i], old_raw, old_bound),
                    (group[2 * i + 1], new_raw, new_bound),
                ):
                    row.update(
                        same_wire=same, raw_passed=raw, passed=bound, changed_refs=raw != bound
                    )
            rows.extend(group)

        def check_sum(total, parts):
            if type(total) is dict:
                for k, value in total.items():
                    check_sum(value, [part[k] for part in parts])
            else:
                self.assertEqual(total, sum(parts))

        result = summarize(rows)
        for block in result["by_wire"].values():
            self.assertEqual(block["pairs"], 18)
            for a, cells in block["raw_to_bound"].items():
                for b, count in cells.items():
                    self.assertEqual(count, 3 if a == b == "both" else 1)
        for scope in (result, *result["by_domain"].values()):
            check_sum(scope["overall"], scope["by_wire"].values())
        check_sum(result["overall"], [d["overall"] for d in result["by_domain"].values()])

    def test_domain_local_families_no_identifiers_order_or_mutation(self):
        rows = grid() + grid("beta", start=20001) + grid("beta", "other-marker", 30001)
        fail(rows[0])
        fail(rows[-1])
        saved = deepcopy(rows)
        result = summarize(rows)
        self.assertEqual(rows, saved)
        self.assertEqual(result, summarize(rows[::-1]))
        self.assertEqual(result["families"], 3)
        self.assertEqual(result["overall"]["pairs"], 18)
        self.assertEqual(result["by_domain"]["alpha"]["overall"]["raw"]["net"], 1)
        beta = result["by_domain"]["beta"]
        self.assertEqual(beta["families"], 2)
        self.assertEqual(beta["by_wire"]["same_wire"]["bound"]["net"], -1)
        self.assertEqual(result["overall"]["bound"]["net"], 0)
        encoded = json.dumps(result, allow_nan=False)
        for value in ("marker", "ordinal", "10001", "20001", "30001", "ignored"):
            self.assertNotIn(value, encoded)

    def test_reject_incomplete_or_duplicate_grid_and_reused_ordinal(self):
        rows = grid()
        for bad in (
            None,
            [],
            tuple(rows),
            rows[:-1],
            rows[:6],
            rows[2:],
            rows + rows[:1],
            rows[:-1] + rows[:1],
            rows + grid(start=20001),
            rows + grid("beta"),
        ):
            with self.assertRaises(ValueError):
                summarize(bad)

    def test_strict_types_required_fields_and_consistency(self):
        rows = grid()
        for key in rows[0].keys() - {"ignored"}:
            first = rows[0].copy()
            del first[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                summarize([first, *rows[1:]])
        for key, value in rows[0].items():
            if type(value) is bool:
                with self.subTest(key=key), self.assertRaises(ValueError):
                    summarize([{**rows[0], key: int(value)}, *rows[1:]])
        for change in (
            {"ordinal": True},
            {"ordinal": -1},
            {"rep": 3},
            {"rep": False},
            {"domain": "alpha "},
            {"family": ""},
            {"family": "new"},
            {"domain": "beta"},
            {"arm": "other"},
            {"arm": []},
            {"same_wire": False},
            {"complete": False},
            {"raw_passed": False},
            {"passed": False},
            {"raw_passed": False, "passed": False, "complete": False},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                summarize([{**rows[0], **change}, *rows[1:]])


if __name__ == "__main__":
    unittest.main()
