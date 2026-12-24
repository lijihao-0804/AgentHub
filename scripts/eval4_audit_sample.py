"""Retrospective sampling replay over the pinned external JudgmentBench assignments.

One assignment compares two anonymized answers. It does not measure correctness
or qualify a local judge. Fixed distributions and quotas, no active inference.
"""

import json
import sys
from collections import defaultdict
from fractions import Fraction
from math import sqrt
from pathlib import Path

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.audit_design import audit_sample, draw
from scripts.eval4_judgmentbench import REVISION, load_pairs

_SEED = canonical_json_hash(["e4", "expert-review", "finite-demo-v1"])
_QUOTAS = {
    "simple": {0: 153},
    "proportional": {0: 32, 1: 72, 2: 49},
    "disagreement_first": {0: 92, 1: 42, 2: 19},
}


def design_moments(frame, quotas, target):
    """Full-label audit only: design expectation and exact finite-population variance."""
    groups = defaultdict(list)
    for key, group in frame.items():
        groups[group].append(target[key])
    population = len(target)
    total_selected = sum(quotas.values())
    truth = Fraction(sum(target.values()), population)
    measures = {}
    for weighted in (True, False):
        expectation = variance = Fraction()
        for group, values in groups.items():
            size = len(values)
            n = quotas[group]
            proportion = Fraction(sum(values), size)
            weight = Fraction(size, population) if weighted else Fraction(n, total_selected)
            expectation += weight * proportion
            if n < size:
                variance += (
                    weight**2 * proportion * (1 - proportion) * Fraction(size - n, n * (size - 1))
                )
        bias = expectation - truth
        measures["weighted" if weighted else "naive"] = {
            "expectation": float(expectation),
            "bias": float(bias),
            "standard_error": sqrt(variance),
            "rmse": sqrt(variance + bias**2),
        }
    return measures


def replay(rows):
    if len(rows) != 1530 or any(len(r.judges) != 8 for r in rows):
        raise ValueError("Expected the full fixed external frame")
    result = {"revision": REVISION, "unit": "published-assignment", "plans": {}}
    for name, quotas in _QUOTAS.items():
        frame = {
            r.assignment: (0 if name == "simple" or r.support <= 5 else 1 if r.support < 8 else 2)
            for r in rows
        }
        frozen = draw(frame, quotas, seed=_SEED)
        block = {"design": frozen.design_hash, "draw": frozen.draw_hash}
        for endpoint, target in (
            ("fixed_judge", {r.assignment: r.judges[0] == r.human for r in rows}),
            ("strict_majority", {r.assignment: r.match for r in rows}),
        ):
            block[endpoint] = {
                "review": audit_sample(
                    frame,
                    quotas,
                    seed=_SEED,
                    draw_hash=frozen.draw_hash,
                    observed={key: target[key] for key in frozen.selected},
                ),
                "known_population_rate": sum(target.values()) / len(target),
                "moments": design_moments(frame, quotas, target),
            }
        result["plans"][name] = block
    return result


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m scripts.eval4_audit_sample <pinned-directory>")
    print(json.dumps(replay(load_pairs(Path(sys.argv[1]))), sort_keys=True))
