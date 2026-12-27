"""Offline exact-match scoring. No prompt, raw vote, or item ID in reports.

Separate routing and abstention errors as motivated by Larson et al. (D19-1131).
All-correct is tau-bench pass^k at k = observed trials (arXiv:2406.12045,
sierra-research/tau-bench, tau_bench/run.py). First means chronological first.
"""

from collections import defaultdict
from itertools import combinations

from packages.evaluation.intent import OBJECTIVES

_CLARIFY = "CLARIFY"
_LABELS = frozenset(OBJECTIVES) | {_CLARIFY}


def _name(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


def _validate(rows: list[dict]) -> dict[str, int]:
    if type(rows) is not list or not rows:
        raise ValueError("expected a nonempty list")
    seen = set()
    widths = {}
    for index, row in enumerate(rows):
        if type(row) is not dict or row.keys() != {"id", "language", "gold", "predictions"}:
            raise ValueError(f"row {index}: invalid fields")
        if not _name(row["id"]) or not _name(row["language"]):
            raise ValueError(f"row {index}: invalid id or language")
        if row["id"] in seen:
            raise ValueError(f"row {index}: duplicate id")
        seen.add(row["id"])
        if type(row["gold"]) is not str or row["gold"] not in _LABELS:
            raise ValueError(f"row {index}: invalid gold")
        predictions = row["predictions"]
        if type(predictions) is not dict or not predictions:
            raise ValueError(f"row {index}: expected arms")
        if index and predictions.keys() != widths.keys():
            raise ValueError(f"row {index}: inconsistent arms")
        for arm, votes in predictions.items():
            if not _name(arm) or type(votes) is not list or not votes:
                raise ValueError(f"row {index}: invalid arm or trials")
            if widths.setdefault(arm, len(votes)) != len(votes):
                raise ValueError(f"row {index}: inconsistent trial count")
            for vote in votes:
                if vote is not None and (type(vote) is not str or vote not in _LABELS):
                    raise ValueError(
                        f"row {index}: invalid prediction label, encode failures as null"
                    )
    return dict(sorted(widths.items()))


def _rate(count: int, total: int) -> dict:
    return {"count": count, "total": total, "rate": count / total if total else None}


def _score(trials) -> dict:
    total = ambiguous = correct = false_accept = misroute = over_clarify = invalid = 0
    for gold, vote in trials:
        total += 1
        ambiguous += gold == _CLARIFY
        if vote is None:
            invalid += 1
        elif vote == gold:
            correct += 1
        elif gold == _CLARIFY:
            false_accept += 1
        elif vote == _CLARIFY:
            over_clarify += 1
        else:
            misroute += 1
    return {
        "accuracy": _rate(correct, total),
        "invalid": _rate(invalid, total),
        "false_accept": _rate(false_accept, ambiguous),
        "misroute": _rate(misroute, total - ambiguous),
        "over_clarify": _rate(over_clarify, total - ambiguous),
    }


def _paired(left: list[bool], right: list[bool]) -> dict:
    both = sum(a and b for a, b in zip(left, right, strict=True))
    return {
        "left_wins": sum(left) - both,
        "right_wins": sum(right) - both,
        "both_correct": both,
        "both_wrong": len(left) - sum(left) - sum(right) + both,
    }


def _group(rows: list[dict], widths: dict[str, int]) -> dict:
    arms = {}
    gold = [row["gold"] for row in rows]
    # Length of each item's initial correct streak gives every shared-k comparison.
    streaks = {}
    for arm, k in widths.items():
        votes = [row["predictions"][arm] for row in rows]
        per_trial = [_score(zip(gold, column, strict=True)) for column in zip(*votes, strict=True)]
        streaks[arm] = [
            next((i for i, vote in enumerate(seq) if vote != target), k)
            for target, seq in zip(gold, votes, strict=True)
        ]
        arms[arm] = {
            "trials": k,
            "first": per_trial[0],
            "per_trial": per_trial,
            "pooled": _score(
                (target, vote) for target, seq in zip(gold, votes, strict=True) for vote in seq
            ),
            "all_correct": _rate(streaks[arm].count(k), len(rows)),
        }
    pairs = []
    for left, right in combinations(widths, 2):
        shared = min(widths[left], widths[right])
        pairs.append(
            {
                "left": left,
                "right": right,
                "first": _paired([s >= 1 for s in streaks[left]], [s >= 1 for s in streaks[right]]),
                "shared_trials": shared,
                "all_shared_correct": _paired(
                    [s >= shared for s in streaks[left]], [s >= shared for s in streaks[right]]
                ),
            }
        )
    return {"n": len(rows), "arms": arms, "paired": pairs}


def summarize(rows: list[dict]) -> dict:
    """Validate the entire matrix before stratifying. Undefined rates are JSON null.

    Each row has exactly id, language, gold and predictions. IDs, languages and
    arm names are nonempty unpadded strings. Use None for missing/invalid calls.
    Unknown label strings are schema errors. Each arm has a fixed positive width.
    Pairs compare items once, at first trial and over the common chronological
    prefix. Full-width all_correct rates may refer to different repeat counts.
    """
    widths = _validate(rows)
    groups = defaultdict(list)
    for row in rows:
        groups[row["language"]].append(row)
    return {
        **_group(rows, widths),
        "by_language": {lang: _group(groups[lang], widths) for lang in sorted(groups)},
    }
