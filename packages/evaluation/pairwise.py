"""Pairwise comparison ranking: Online Elo & Bradley-Terry MLE (E6)."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PairwiseMatch:
    """One anonymous pairwise comparison outcome.

    ``outcome`` must be one of ``"A"``, ``"B"``, ``"TIE"``, or ``"BOTH_BAD"``.
    ``BOTH_BAD`` is scored 0.5/0.5 for ranking while tracked separately so teams
    can see how often users disliked both answers.
    """

    model_a: str
    model_b: str
    outcome: str

    def __post_init__(self) -> None:
        if self.outcome not in {"A", "B", "TIE", "BOTH_BAD"}:
            raise ValueError(f"Unsupported pairwise outcome: {self.outcome}")
        if self.model_a == self.model_b:
            raise ValueError("Pairwise match requires two distinct models")


def _score_pair(outcome: str) -> tuple[float, float]:
    if outcome == "A":
        return 1.0, 0.0
    if outcome == "B":
        return 0.0, 1.0
    return 0.5, 0.5


def expected_elo_score(rating_a: float, rating_b: float) -> float:
    return 1.0 / (1.0 + 10.0 ** ((rating_b - rating_a) / 400.0))


def compute_online_elo(
    matches: Sequence[PairwiseMatch],
    *,
    initial_rating: float = 1000.0,
    k_factor: float = 4.0,
) -> dict[str, Any]:
    """Sequential Elo update over ordered pairwise matches."""

    ratings: dict[str, float] = {}
    match_counts: dict[str, int] = defaultdict(int)
    both_bad_count = 0
    tie_count = 0

    for match in matches:
        ratings.setdefault(match.model_a, initial_rating)
        ratings.setdefault(match.model_b, initial_rating)
        exp_a = expected_elo_score(ratings[match.model_a], ratings[match.model_b])
        exp_b = 1.0 - exp_a
        score_a, score_b = _score_pair(match.outcome)
        ratings[match.model_a] += k_factor * (score_a - exp_a)
        ratings[match.model_b] += k_factor * (score_b - exp_b)
        match_counts[match.model_a] += 1
        match_counts[match.model_b] += 1
        if match.outcome == "BOTH_BAD":
            both_bad_count += 1
        elif match.outcome == "TIE":
            tie_count += 1

    leaderboard = [
        {
            "model": model,
            "rating": round(rating, 2),
            "matches": match_counts[model],
        }
        for model, rating in sorted(ratings.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    total = len(matches)
    return {
        "method": "online_elo",
        "k_factor": k_factor,
        "total_matches": total,
        "tie_count": tie_count,
        "both_bad_count": both_bad_count,
        "both_bad_rate": (both_bad_count / total) if total else None,
        "leaderboard": leaderboard,
    }


def fit_bradley_terry(
    matches: Sequence[PairwiseMatch],
    *,
    base_rating: float = 1000.0,
    max_iter: int = 500,
    tol: float = 1e-7,
    smoothing: float = 1e-4,
) -> dict[str, Any]:
    """Order-invariant Bradley-Terry MLE fitted via MM iterations, scaled to Elo-400."""

    models = sorted({m.model_a for m in matches} | {m.model_b for m in matches})
    if not models:
        return {
            "method": "bradley_terry",
            "total_matches": 0,
            "both_bad_count": 0,
            "both_bad_rate": None,
            "leaderboard": [],
        }

    wins: dict[str, float] = {m: 0.0 for m in models}
    pair_totals: dict[tuple[str, str], float] = defaultdict(float)
    match_counts: dict[str, int] = defaultdict(int)
    both_bad_count = 0

    for match in matches:
        sa, sb = _score_pair(match.outcome)
        wins[match.model_a] += sa
        wins[match.model_b] += sb
        pair_totals[(match.model_a, match.model_b)] += 1.0
        pair_totals[(match.model_b, match.model_a)] += 1.0
        match_counts[match.model_a] += 1
        match_counts[match.model_b] += 1
        if match.outcome == "BOTH_BAD":
            both_bad_count += 1

    strength: dict[str, float] = {m: 1.0 for m in models}
    for _ in range(max_iter):
        next_strength: dict[str, float] = {}
        for m in models:
            denom = 0.0
            for other in models:
                if other == m:
                    continue
                n_ij = pair_totals.get((m, other), 0.0)
                if n_ij > 0.0:
                    denom += n_ij / (strength[m] + strength[other])
            next_strength[m] = (wins[m] + smoothing) / (denom + smoothing) if denom > 0 else 1.0
        # Normalize geometric mean to 1.0
        log_mean = sum(math.log(max(v, 1e-12)) for v in next_strength.values()) / len(models)
        scale = math.exp(log_mean)
        max_diff = 0.0
        for m in models:
            normalized = next_strength[m] / scale
            max_diff = max(max_diff, abs(normalized - strength[m]))
            strength[m] = normalized
        if max_diff < tol:
            break

    elo_scale = 400.0 / math.log(10.0)
    ratings = {m: base_rating + elo_scale * math.log(max(strength[m], 1e-12)) for m in models}
    leaderboard = [
        {
            "model": model,
            "rating": round(rating, 2),
            "matches": match_counts[model],
        }
        for model, rating in sorted(ratings.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    total = len(matches)
    return {
        "method": "bradley_terry",
        "total_matches": total,
        "both_bad_count": both_bad_count,
        "both_bad_rate": (both_bad_count / total) if total else None,
        "leaderboard": leaderboard,
    }


__all__ = [
    "PairwiseMatch",
    "compute_online_elo",
    "expected_elo_score",
    "fit_bradley_terry",
]
