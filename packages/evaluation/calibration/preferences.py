"""Diagnostic calibration of *matched* preference votes.

A professional chose one output from a pair. Each judge saw exactly that
assignment. Agreement predicts that individual choice, not correctness or
consensus. Never feed this result into the required-scorer admission gate.
"""

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from math import fsum
from random import Random
from statistics import quantiles

from packages.evaluation.calibration.panel_agreement import _digest

_THRESHOLD = Fraction(4, 5)
_DRAWS = 2000


@dataclass(frozen=True, slots=True)
class Preference:
    assignment: str
    task: str
    reviewer: str
    human: str
    judges: tuple[str, ...]  # the first is the fixed reference judge

    @property
    def support(self) -> int:
        a = self.judges.count("A")
        return max(a, len(self.judges) - a)

    @property
    def match(self) -> bool:
        return 2 * self.judges.count(self.human) > len(self.judges)


def _validate(rows):
    if not rows or not all(isinstance(r, Preference) for r in rows):
        raise ValueError("Expected paired preference records")
    seen = set()
    for row in rows:
        for key in (row.assignment, row.task, row.reviewer):
            if key != _digest(key):
                raise ValueError("Use canonical opaque identifiers")
        if (
            row.assignment in seen
            or type(row.judges) is not tuple
            or not 2 <= len(row.judges) <= 32
            or len(row.judges) != len(rows[0].judges)
            or any(type(c) is not str or c not in ("A", "B") for c in (*row.judges, row.human))
        ):
            raise ValueError("Duplicate or inconsistent assignment")
        seen.add(row.assignment)


def _fit(rows, panel_size):
    """Pooled adjacent violators on majority size with a 1:1 prior in each bin."""
    if not any(row.support * 2 > panel_size for row in rows):
        raise ValueError("No decisive calibration assignments")
    blocks = []
    for votes in range(panel_size // 2 + 1, panel_size + 1):
        cohort = [row for row in rows if row.support == votes]
        blocks.append(([votes], 1 + sum(r.match for r in cohort), 2 + len(cohort)))
        while len(blocks) >= 2:
            a, x, n = blocks[-2]
            b, y, m = blocks[-1]
            if x * m <= y * n:
                break
            blocks[-2:] = [(a + b, x + y, n + m)]
    return {bin_id: Fraction(correct, n) for group, correct, n in blocks for bin_id in group}


def _ratio(num, denom):
    return num / denom if denom else None


def _evaluate(rows, fitted):
    judged = [r for r in rows if r.support in fitted]
    automatic = [r for r in judged if fitted[r.support] >= _THRESHOLD]
    raw = fsum((r.support / len(r.judges) - r.match) ** 2 for r in judged)
    calibrated = fsum((float(fitted[r.support]) - r.match) ** 2 for r in judged)
    auto_correct = sum(r.match for r in automatic)
    matches = sum(r.match for r in judged)
    return {
        "assignments": len(rows),
        "tasks": len({r.task for r in rows}),
        "reviewers": len({r.reviewer for r in rows}),
        "reference_matches": sum(r.judges[0] == r.human for r in rows),
        "ties": len(rows) - len(judged),
        "panel_matches": matches,
        "panel_conditional": _ratio(matches, len(judged)),
        "panel_plan_agreement": _ratio(matches, len(rows)),
        "automatic": len(automatic),
        "automatic_matches": auto_correct,
        "automatic_coverage": _ratio(len(automatic), len(rows)),
        "automatic_conditional": _ratio(auto_correct, len(automatic)),
        "referred": len(rows) - len(automatic),
        "raw_brier": _ratio(raw, len(judged)),
        "calibrated_brier": _ratio(calibrated, len(judged)),
        "brier_improvement": _ratio(raw - calibrated, len(judged)),
    }


def _crossed_intervals(rows, fitted, seed):
    """Pigeonhole bootstrap on task and reviewer, keeping mirrored votes paired."""
    tasks = sorted({r.task for r in rows})
    reviewers = sorted({r.reviewer for r in rows})
    draws = _DRAWS if min(len(tasks), len(reviewers)) > 1 else 0
    rng = Random(seed)
    values = {
        k: []
        for k in (
            "reference_agreement",
            "panel_plan_agreement",
            "panel_minus_reference",
            "automatic_coverage",
            "automatic_conditional",
            "brier_improvement",
        )
    }
    # Evaluate each occupied cell once. Multiple votes from a task/reviewer
    # combination travel together even in an incomplete assignment matrix.
    cells = {}
    for r in rows:
        key = (r.task, r.reviewer)
        c = cells.setdefault(key, [0, 0, 0, 0, 0, 0, 0.0])
        c[0] += 1
        c[1] += int(r.judges[0] == r.human)
        if r.support not in fitted:
            continue
        p = fitted[r.support]
        c[2] += int(r.match)
        c[3] += 1
        c[4] += int(p >= _THRESHOLD)
        c[5] += int(p >= _THRESHOLD and r.match)
        c[6] += (r.support / len(r.judges) - r.match) ** 2 - (float(p) - r.match) ** 2
    for _ in range(draws):
        tc = Counter(rng.choices(tasks, k=len(tasks)))
        rc = Counter(rng.choices(reviewers, k=len(reviewers)))
        totals = [0] * 7
        for (task, reviewer), vec in cells.items():
            weight = tc[task] * rc[reviewer]
            if weight:
                for i, x in enumerate(vec):
                    totals[i] += x * weight
        n, reference, panel, judged, auto, correct, gain = totals
        if n:
            values["reference_agreement"].append(reference / n)
            values["panel_plan_agreement"].append(panel / n)
            values["panel_minus_reference"].append((panel - reference) / n)
            values["automatic_coverage"].append(auto / n)
        if auto:
            values["automatic_conditional"].append(correct / auto)
        if judged:
            values["brier_improvement"].append(gain / judged)
    out = {}
    for key, samples in values.items():
        cuts = quantiles(samples, n=40, method="inclusive") if len(samples) >= 2 else None
        out[key] = {"defined": len(samples), "ci95": [cuts[0], cuts[-1]] if cuts else None}
    return {"method": "pigeonhole_fixed_fit", "draws": draws, "seed": seed, "intervals": out}


def audit_preferences(rows: list[Preference], *, seed: int = 7) -> dict:
    """Reserve the first third of opaque task and reviewer keys independently.

    Keys must be derived with a fixed, predeclared hash before looking at labels.
    Selection, calibration and uncertainty all use the same assignment unit.
    Ties never count as agreement. Intervals condition on the fixed fit and
    the resample having a defined statistic.
    """
    _validate(rows)
    if type(seed) is not int or not 0 <= seed < 2**64:
        raise ValueError("Invalid seed")
    tasks = sorted({row.task for row in rows})
    reviewers = sorted({row.reviewer for row in rows})
    reserved_tasks = set(tasks[: len(tasks) // 3])
    reserved_reviewers = set(reviewers[: len(reviewers) // 3])
    groups = {"fit": [], "new_task": [], "new_reviewer": [], "new_both": []}
    for row in sorted(rows, key=lambda r: r.assignment):
        task = row.task in reserved_tasks
        reviewer = row.reviewer in reserved_reviewers
        cohort = ("fit", "new_task", "new_reviewer", "new_both")[task + 2 * reviewer]
        groups[cohort].append(row)
    if not groups["new_both"] or not groups["fit"]:
        raise ValueError("Missing disjoint evaluation cohort")
    fitted = _fit(groups["fit"], len(rows[0].judges))
    primary = groups["new_both"]
    return {
        "diagnostic_only": True,
        "protocol": "matched-preferences-v1",
        "threshold": float(_THRESHOLD),
        "judges": len(rows[0].judges),
        "fit_curve": [{"support": k, "probability": float(p)} for k, p in sorted(fitted.items())],
        "groups": {k: _evaluate(v, fitted) for k, v in groups.items()},
        "primary_by_human_position": {
            side: _evaluate([r for r in primary if r.human == side], fitted) for side in ("A", "B")
        },
        "primary_uncertainty": _crossed_intervals(primary, fitted, seed),
    }
