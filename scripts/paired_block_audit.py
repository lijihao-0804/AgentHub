"""Recompute a preregistered family of paired macro comparisons from cluster totals.

An anonymised block is [number of cases, sum before, sum after, wins, ties, losses].
Each case contributes once. For a repeated success endpoint reduce to one indicator
per case before aggregation. Missing outputs must already be retained in those
scores. This verifier cannot attest to provenance, billing or outcome assignment.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from math import isclose
from pathlib import Path

from packages.evaluation.statistics.methods import holm_adjust
from packages.evaluation.statistics.paired_contrast import PairedValue, paired_contrast


def _decode(name, rows, n):
    if not isinstance(rows, list) or not 2 <= len(rows) <= 100_000:
        raise ValueError("A comparison requires independent blocks")
    blocks = []
    total_wins = total_ties = total_losses = 0
    for i, row in enumerate(rows):
        if not isinstance(row, list) or len(row) != 6:
            raise ValueError("Unexpected block shape")
        size, before, after, wins, ties, losses = row
        if (
            any(type(v) is not int or not 0 <= v <= 1000000 for v in (size, wins, ties, losses))
            or size == 0
            or wins + ties + losses != size
        ):
            raise ValueError("Invalid block size or discordance counts")
        if any(type(v) not in (float, int) or not 0 <= v <= size for v in (before, after)):
            raise ValueError("Expected bounded sums")
        if (min(before, after) == 0 or max(before, after) == size) and wins and losses:
            raise ValueError("No mixed outcomes at a boundary")
        delta = after - before
        if not -losses - 1e-9 <= delta <= wins + 1e-9 or (
            wins == 0
            and losses > 0
            and delta >= 0
            or losses == 0
            and wins > 0
            and delta <= 0
            or ties == size
            and delta != 0
        ):
            raise ValueError("Inconsistent direction")
        total_wins += wins
        total_ties += ties
        total_losses += losses
        key = f"{name}-{i:08d}"
        blocks.append(PairedValue(key, key, before, after, size, size))
    if type(n) is not int or total_wins + total_ties + total_losses != n:
        raise ValueError("Denominator drift")
    return blocks, dict(wins=total_wins, ties=total_ties, losses=total_losses)


def calculate(receipt):
    """Preserve block order for the fixed-seed permutation and bootstrap draws."""
    if not isinstance(receipt, dict) or set(receipt) != {
        "seed",
        "resamples",
        "denominators",
        "blocks",
    }:
        raise ValueError("Expected a frozen block receipt")
    sizes = receipt["denominators"]
    data = receipt["blocks"]
    if (
        not isinstance(sizes, dict)
        or not isinstance(data, dict)
        or data.keys() != sizes.keys()
        or not 1 <= len(data) <= 20
    ):
        raise ValueError("Missing or unexpected comparison")
    if (
        type(receipt["seed"]) is not int
        or type(receipt["resamples"]) is not int
        or not 100 <= receipt["resamples"] <= 50_000
    ):
        raise ValueError("Invalid resampling options")
    results = {}
    for name, rows in data.items():
        if type(name) is not str or not name.strip():
            raise ValueError("Invalid comparison name")
        blocks, counts = _decode(name, rows, sizes[name])
        out = asdict(paired_contrast(blocks, seed=receipt["seed"], bootstrap=receipt["resamples"]))
        if out["two_sided"] is None or out["interval95"] is None:
            raise ValueError("Inconclusive paired sample")
        # The ratio estimator takes one weighted input per cluster, so its
        # input count is not the case-level denominator of the original plan.
        out.update(counts, cases=sizes[name])
        results[name] = out
    for name, p in holm_adjust([(name, d["two_sided"]) for name, d in results.items()]).items():
        results[name]["holm_p"] = p
    return results


def verify(receipt, frozen):
    results = calculate(receipt)

    def same(x, y):
        if type(x) is float:
            return type(y) in (int, float) and isclose(x, y, rel_tol=1e-10, abs_tol=1e-12)
        if isinstance(x, tuple):
            return (
                isinstance(y, (list, tuple))
                and len(x) == len(y)
                and all(same(i, j) for i, j in zip(x, y, strict=True))
            )
        if isinstance(x, dict):
            return isinstance(y, dict) and x.keys() == y.keys() and all(same(x[k], y[k]) for k in x)
        return type(x) is type(y) and x == y

    if not same(results, frozen):
        raise ValueError("Published comparison does not match the block receipt")
    return results


def _unique(pairs):
    output = dict(pairs)
    if len(output) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return output


def verify_report(report):
    """Check all supplied comparisons, including explicitly separate follow-ups."""
    if not isinstance(report, dict) or not {"receipt", "primary"} <= report.keys():
        raise ValueError("Missing primary comparisons")
    results = verify(report["receipt"], report["primary"])
    extras = report.get("additional_audits", [])
    if not isinstance(extras, list) or len(extras) > 10:
        raise ValueError("Invalid comparison family list")
    used = set()
    for panel in extras:
        if not isinstance(panel, dict) or set(panel) != {"receipt", "primary", "family"}:
            raise ValueError("Incomplete comparison family")
        name = panel["family"]
        if not isinstance(name, str) or not name.strip() or name in used:
            raise ValueError("Duplicate or invalid comparison family")
        used.add(name)
        verify(panel["receipt"], panel["primary"])
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    report = json.loads(args.report.read_text(encoding="utf8"), object_pairs_hook=_unique)
    results = verify_report(report)
    print(json.dumps(results, allow_nan=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
