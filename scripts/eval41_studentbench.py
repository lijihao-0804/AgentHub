"""Human-to-human reversal risk. Only pinned public CSVs enter memory.

StudentBench, Northcutt et al., Handshake AI Research, CC BY 4.0.
See docs/reviews/evaluation-v41-transactions.md for provenance and scope.
Only the explicit module entry point fetches the two pinned public tables.
"""

import csv
import hashlib
import io
import json
import sys
from collections import Counter, defaultdict
from itertools import permutations
from pathlib import Path
from urllib.request import urlopen

import numpy as np

REV = "304c8d63c726e72b60510bba3a44454fc0726721"
ROOT = (
    f"https://huggingface.co/datasets/handshake-ai-research/studentbench/resolve/{REV}/"
    "2_human_ai_vs_ai_lesson_plan_rubric_grading_data/gre_quant/"
)
SESSIONS = "human_grading_sessions.csv"
GRADES = "rubric_grades.csv"
DIGESTS = {
    SESSIONS: (317969, "8e9d822cda911a42569d17ef2d3b4e2ab3d3a67b579932d0cdd124baae4273b5"),
    GRADES: (4375156, "a71a4b64ee0f027d8929f2b163bd16b4e64a4bf935135551a43caca5df708aa0"),
}
SEED, REPS = 41225, 4000


def rows(name, columns):
    size, digest = DIGESTS[name]
    with urlopen(ROOT + name, timeout=30) as response:
        data = response.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Public source changed")
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    for row in reader:
        values = tuple(row[key] for key in columns.split())
        if not all(values):
            raise ValueError("Missing field")
        yield values


def align(sessions, ratings):
    index, comparisons, owners = {}, {}, {}
    panels = defaultdict(dict)
    for gid, cid, subject, expert, a, b in sessions:
        pair = subject, *sorted((a, b))
        if gid in index or a == b or comparisons.setdefault(cid, pair) != pair:
            raise ValueError("Nonunique event or inconsistent comparison")
        if any(owners.setdefault(plan, subject) != subject for plan in (a, b)):
            raise ValueError("Plan spans multiple pretests")
        index[gid] = pair, expert, 1 if a < b else -1
    for gid, criterion, score in ratings:
        if criterion != "answer_key_accuracy":
            continue
        if gid not in index or score not in {"-2", "-1", "0", "1", "2"}:
            raise ValueError("Invalid rating")
        pair, reviewer, sign = index.pop(gid)
        if reviewer in panels[pair]:
            raise ValueError("Repeated reviewer on the same pair")
        panels[pair][reviewer] = sign * int(score)
    if index or len(panels) != len(comparisons):
        raise ValueError("Missing ratings or nonunique comparison identity")
    return panels


def counts(votes):
    # Equal weight per plan pair, then uniform ordered draws without replacement.
    # First-vote ties contribute only to the denominator for coverage.
    # For directed rows (slight/strong), columns mean same/tie/reversed.
    if len(votes) < 2 or any(type(v) is not int or not -2 <= v <= 2 for v in votes):
        raise ValueError("Use at least two valid reviewer votes")
    table = np.zeros((3, 3))
    for a, b in permutations(votes, 2):
        col = 1 if not b else (2 if a * b < 0 else 0)
        table[abs(a), col] += 1
    return table / table.sum()


def brier(test, train):
    # Shape (..., held-out group, strength, outcome); exclude first-vote ties.
    n = train.sum(axis=-1)
    y = train[..., 2]
    if np.any(n <= 0):
        raise ValueError("Missing training stratum")
    by_strength = y / n
    pooled = y.sum(axis=-1, keepdims=True) / n.sum(axis=-1, keepdims=True)
    positive = test[..., 2]
    negative = test[..., :2].sum(axis=-1)

    def loss(p):
        return (positive * (1 - p) ** 2 + negative * p**2).sum(axis=(-2, -1)) / test.sum(
            axis=(-3, -2, -1)
        )

    base, candidate = loss(pooled), loss(by_strength)
    return {"pooled": base, "by_strength": candidate, "gain": base - candidate}


def measures(groups):
    total = groups.sum(axis=-3)
    directed = groups[..., 1:, :]
    # Holding out a pretest removes all its bootstrap copies from the fit.
    scores = brier(directed, directed.sum(axis=-3, keepdims=True) - directed)
    out = {f"brier_{k}": v for k, v in scores.items()}
    for label, cells in (
        ("directed", total[..., 1:, :].sum(axis=-2)),
        ("slight", total[..., 1, :]),
        ("strong", total[..., 2, :]),
    ):
        size = cells.sum(axis=-1)
        out[label + "_coverage"] = size / total.sum(axis=(-2, -1))
        for j, result in enumerate(("same", "tie", "opposite")):
            out[label + "_" + result] = cells[..., j] / size
    out["slight_minus_strong"] = out["slight_opposite"] - out["strong_opposite"]
    return out


def summarize(groups):
    rng = np.random.default_rng(SEED)
    g = len(groups)
    point = measures(groups)
    samples = defaultdict(list)
    for _ in range(REPS // 100):
        copies = rng.multinomial(g, np.full(g, 1 / g), size=100)
        for name, value in measures(groups * copies[..., None, None]).items():
            samples[name].extend(value)
    return {
        name: [value, *np.quantile(samples[name], [0.025, 0.975])] for name, value in point.items()
    }


def omit_one(eligible, reviewers):
    estimates = defaultdict(list)
    for omitted in sorted(reviewers):
        grouped = defaultdict(lambda: np.zeros((3, 3)))
        for subject, panel in eligible:
            votes = [v for r, v in panel.items() if r != omitted]
            if len(votes) >= 2:
                grouped[subject] += counts(votes)
        result = measures(np.stack(list(grouped.values())))
        for name in ("strong_opposite", "slight_minus_strong", "brier_gain"):
            estimates[name].append(result[name])
    return {name: [min(v), max(v)] for name, v in estimates.items()}


def analyze(panels):
    eligible = [(key[0], votes) for key, votes in panels.items() if len(votes) >= 2]
    subjects = sorted({s for s, _ in eligible})
    reviewers = {r for _, votes in eligible for r in votes}
    tables = np.stack([counts(p.values()) for _, p in eligible])
    groups = np.stack([tables[[s == t for t, _ in eligible]].sum(axis=0) for s in subjects])

    # Stronger sensitivity check: also omit every training pair touched by
    # any reviewer in the test comparison. Test samples and weights stay fixed.
    allowed = np.array(
        [[s != t and a.keys().isdisjoint(b) for t, b in eligible] for s, a in eligible]
    )
    train = np.einsum("ij,jkl->ikl", allowed, tables)
    strict = brier(tables[:, 1:], train[:, 1:])
    strict["min_training_comparisons"] = int(allowed.sum(axis=1).min())
    return {
        "panel_sizes": dict(sorted(Counter(map(len, panels.values())).items())),
        "sessions": sum(map(len, panels.values())),
        "pretests_all": len({key[0] for key in panels}),
        "eligible_comparisons": len(eligible),
        "eligible_pretests": len(subjects),
        "eligible_reviewers": len(reviewers),
        "eligible_votes": sum(len(v) for _, v in eligible),
        "ordered_draws": sum(len(v) * (len(v) - 1) for _, v in eligible),
        "first_vote_counts": dict(
            sorted(Counter(abs(x) for _, v in eligible for x in v.values()).items())
        ),
        "estimate_p025_p975": summarize(groups),
        "omit_one_reviewer_min_max": omit_one(eligible, reviewers),
        "pretest_and_reviewer_exclusion_brier": strict,
    }


if __name__ == "__main__":
    sessions = rows(
        SESSIONS,
        "grading_id comparison_id review_subject_id human_reviewer_anon_id "
        "lesson_plan_a_id lesson_plan_b_id",
    )
    ratings = rows(GRADES, "grading_id rubric_question_id preference_score")
    result = analyze(align(sessions, ratings))
    result["provenance"] = {
        "revision": REV,
        "source_url": ROOT,
        "verified_bytes_sha256": DIGESTS,
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "python": sys.version.split()[0],
        "numpy": np.__version__,
        "seed": SEED,
        "replicates": REPS,
    }
    print(json.dumps(result, indent=2, allow_nan=False))
