"""Offline GRE Quant human diagnostics. Run python -m scripts.eval4_studentbench ROOT.

Northcutt et al., StudentBench (2026), CC BY 4.0 https://creativecommons.org/licenses/by/4.0/
https://huggingface.co/datasets/handshake-ai-research/studentbench
Derived binary research threshold for answer_key_accuracy only. No individual exports.
"""

import argparse
import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from math import fsum
from pathlib import Path
from random import Random
from statistics import quantiles

from packages.evaluation.calibration.expert_reliability import compare_reliability

REVISION = "304c8d63c726e72b60510bba3a44454fc0726721"
DIRECTORY = "2_human_ai_vs_ai_lesson_plan_rubric_grading_data/gre_quant"
SESSIONS = "human_grading_sessions.csv"
GRADES = "rubric_grades.csv"
_FILES = {
    SESSIONS: (317969, "8e9d822cda911a42569d17ef2d3b4e2ab3d3a67b579932d0cdd124baae4273b5"),
    GRADES: (4375156, "a71a4b64ee0f027d8929f2b163bd16b4e64a4bf935135551a43caca5df708aa0"),
}
_CRITERION = "answer_key_accuracy"
_SEED = 7


def _require(ok):
    if not ok:
        raise ValueError("Invalid StudentBench input")


def _rows(data, columns):
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    header = reader.fieldnames or []
    _require(len(header) == len(set(header)) and set(columns).issubset(header))
    for row in reader:
        _require(None not in row and None not in row.values())
        values = tuple(row[key] for key in columns)
        _require(all(v and v.strip() == v for v in values))
        yield values


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


def _panels(sessions, grades):
    # Index by grading event, never by presentation slot, comparison or model name.
    columns = (
        "grading_id",
        "review_subject_id",
        "human_reviewer_anon_id",
        "lesson_plan_a_id",
        "lesson_plan_b_id",
    )
    index, owners = {}, {}
    for event, subject, reviewer, a, b in _rows(sessions, columns):
        _require(event not in index and a != b)
        for plan in (a, b):
            _require(owners.setdefault(plan, subject) == subject)
        index[event] = subject, reviewer, a, b
    count = len(index)
    _require(count > 0)
    columns = (
        "grading_id",
        "rubric_question_id",
        "lesson_plan_a_rating",
        "lesson_plan_b_rating",
    )
    panels = defaultdict(lambda: defaultdict(set))
    for event, criterion, ra, rb in _rows(grades, columns):
        if criterion != _CRITERION:
            continue
        _require(
            event in index and ra in ("1", "2", "3", "4", "5") and rb in ("1", "2", "3", "4", "5")
        )
        subject, reviewer, a, b = index.pop(event)
        for plan, score in ((a, ra), (b, rb)):
            panels[subject, plan][reviewer].add(int(score))
    _require(not index)
    plan_rows = []
    changed = conflicts = unique = 0
    sizes = Counter()
    for (subject, plan), reviewers in panels.items():
        votes = []
        unique += len(reviewers)
        for ratings in reviewers.values():
            changed += len(ratings) > 1
            if min(ratings) < 4 <= max(ratings):
                conflicts += 1
                continue
            votes.append("PASS" if min(ratings) >= 4 else "REJECT")
        sizes[len(votes)] += 1
        if len(votes) >= 2:
            plan_rows.append(
                {
                    "item_hash": _digest(subject, plan),
                    "family_hash": _digest(subject),
                    "votes": sorted(votes),
                }
            )
    counts = {
        "reviews": count,
        "raw_ratings": 2 * count,
        "pretests": len(set(owners.values())),
        "plans": len(panels),
        "reviewers": len({r for panel in panels.values() for r in panel}),
        "distinct_reviewer_items": unique,
        "excess_repeat_ratings": 2 * count - unique,
        "different_absolute_scores": changed,
        "excluded_binary_conflicts": conflicts,
        "zero_vote_items": sizes[0],
        "single_vote_items": sizes[1],
        "items_by_panel_size": {str(k): sizes[k] for k in sorted(sizes)},
    }
    return plan_rows, counts


def _extra_metrics(rows, boot):
    # Fleiss-type generalization to varying panel sizes: sample an item uniformly,
    # then two different reviewers. Use the same item weights for chance marginals.
    groups = defaultdict(list)
    for row in rows:
        votes = row["votes"]
        n, p = len(votes), votes.count("PASS")
        groups[row["family_hash"]].append((p / n, 2 * p * (n - p) / (n * (n - 1)), 0 < p < n))
    clusters = []
    for key in sorted(groups):
        items = groups[key]
        clusters.append((len(items), *(fsum(col) for col in zip(*items, strict=True))))

    def estimate(sample):
        n, positive, discord, mixed = (fsum(col) for col in zip(*sample, strict=True))
        chance_discord = 2 * (positive / n) * (1 - positive / n)
        return {
            "item_weighted_kappa": 1 - (discord / n) / chance_discord if chance_discord else None,
            "mixed_item_rate": mixed / n,
        }

    stats = estimate(clusters)
    draws = boot["draws"]
    rng = Random(boot["seed"])
    distributions = {name: [] for name in stats}
    for _ in range(draws):
        for name, value in estimate(rng.choices(clusters, k=len(clusters))).items():
            if value is not None:
                distributions[name].append(value)
    intervals = {}
    for name, values in distributions.items():
        cuts = quantiles(values, n=40, method="inclusive") if len(values) >= 2 else None
        intervals[name] = {
            "ci95": [cuts[0], cuts[-1]] if cuts else None,
            "defined_draws": len(values),
            "defined_fraction": len(values) / draws if draws else None,
        }
    return stats, intervals


def _human(rows):
    if not rows:
        return None
    result = compare_reliability(rows, {}, seed=_SEED)
    # Missing predictions earn zero in the shared helper. Never publish those placeholders.
    metrics = ("human_pairwise_agreement", "krippendorff_alpha")
    human = {k: result[k] for k in ("items", "votes", "families", *metrics)}
    boot = result["bootstrap"]
    intervals = {k: boot["intervals"][k] for k in metrics}
    agreement = intervals["human_pairwise_agreement"]
    ci = agreement["ci95"]
    human["human_pairwise_disagreement"] = 1 - human["human_pairwise_agreement"]
    intervals["human_pairwise_disagreement"] = {
        **agreement,
        "ci95": [1 - ci[1], 1 - ci[0]] if ci else None,
    }
    stats, extra_intervals = _extra_metrics(rows, boot)
    human.update(stats)
    metadata = ("method", "draws", "seed", "assumption", "undefined_policy")
    human["bootstrap"] = {
        **{key: boot[key] for key in metadata},
        "intervals": {**intervals, **extra_intervals},
    }
    return human


def analyze_bytes(sessions: bytes, grades: bytes) -> dict:
    """Check both complete pinned byte streams before decoding either."""
    for name, raw in ((SESSIONS, sessions), (GRADES, grades)):
        size, digest = _FILES[name]
        _require(
            type(raw) is bytes and len(raw) == size and hashlib.sha256(raw).hexdigest() == digest
        )
    rows, counts = _panels(sessions, grades)
    return {
        "diagnostic_only": True,
        "revision": REVISION,
        "criterion": _CRITERION,
        "pass_scores": [4, 5],
        "repeat_policy": "collapse_same_binary_exclude_cross_threshold",
        "counts": counts,
        "human": _human(rows),
    }


def analyze(root: Path) -> dict:
    """Read only the two required CSV files under a local snapshot root."""
    _require(not str(root).startswith(("//", "\\\\")))
    data = []
    for name, (size, _) in _FILES.items():
        path = root / DIRECTORY / name
        try:
            for part in (*reversed(path.parents), path):
                _require(not part.is_symlink() and not part.is_junction())
            _require(path.is_file() and path.stat().st_size == size)
            with path.open("rb") as stream:
                data.append(stream.read(size + 1))
        except OSError:
            raise ValueError("Unavailable StudentBench input") from None
    return analyze_bytes(*data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(analyze(args.root), sort_keys=True, allow_nan=False, indent=2))
    except (ValueError, csv.Error):
        parser.exit(2, "Missing, malformed or unverified StudentBench snapshot\n")


if __name__ == "__main__":
    main()
