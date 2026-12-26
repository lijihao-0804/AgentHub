"""Aggregate CTX47 receipts without emitting identifiers or request content."""

from collections import Counter
from math import fsum

from scripts.ctx43_cost import _latency

from scripts import ctx46_long_metrics as prior

_ROUTES = ("model", "conflict", "local")


def _index(rows):
    return prior.legacy._index(rows, per_domain=8, arms=prior._ARMS, local_routes=_ROUTES[1:])


def _interval(strata, stable):
    """Exact percentile bootstrap by domain, resampling paired scenario triples.

    Integer multiplicities enumerate the distribution of the total gain without
    Monte Carlo error. Each domain draws eight scenarios with replacement.
    """
    weights = {0: 1}
    denominator = 0
    for group in strata:
        gains = Counter()
        for start in range(0, len(group), 3):
            counts = [
                sum(all(r["passed"] for r in pair[i]) for pair in group[start : start + 3])
                for i in range(2)
            ]
            a, b = counts
            gains[(int(b == 3) - int(a == 3)) if stable else b - a] += 1
        for _ in range(gains.total()):
            updated = Counter()
            for total, n in weights.items():
                for gain, m in gains.items():
                    updated[total + gain] += n * m
            weights = updated
            denominator += 1 if stable else 3

    def quantile(percent):
        cumulative = 0
        target = sum(weights.values()) * percent
        for gain, weight in sorted(weights.items()):
            cumulative += weight
            if cumulative * 1000 >= target:
                return gain / denominator
        raise AssertionError("Empty bootstrap distribution")

    return [quantile(25), quantile(975)]


def _usage(data, rows):
    model = [r for r in rows if r["route"] == "model"]
    data["routes"] = {k: sum(r["route"] == k for r in rows) for k in _ROUTES}
    data["model_calls"] = len(model)
    data["cache_observed"] = sum(r["cached_tokens"] is not None for r in model)
    data["model_ms"] = _latency([{"elapsed_ms": r["model_ms"], "first_ms": None} for r in model])[
        "elapsed_ms"
    ]
    data["total_elapsed_ms"] = fsum(r["elapsed_ms"] for r in rows)
    data["total_model_ms"] = fsum(r["model_ms"] for r in model)


def _block(strata):
    group = [pair for domain in strata for pair in domain]
    result = prior._block(group)
    for i, arm in enumerate(prior._ARMS):
        sessions = [pair[i] for pair in group]
        data = result[arm]
        _usage(data, [row for session in sessions for row in session])
        for turn, detail in result["by_turn"].items():
            _usage(detail[arm], [s[int(turn) - 1] for s in sessions])
        wins = Counter(s[0]["ordinal"] for s in sessions if all(r["passed"] for r in s))
        episodes = {s[0]["ordinal"] for s in sessions}
        data["episodes_by_all8_count"] = {
            str(k): sum(wins[q] == k for q in episodes) for k in range(4)
        }
    paired = result["paired"]
    paired["interval_method"] = "exact_domain_stratified_paired_episode_bootstrap"
    for metric in ("all8", "all24"):
        paired[metric]["ci95"] = _interval(strata, metric == "all24")
    return result


def summarize(rows: list[dict]) -> dict:
    """Compare candidate minus baseline. Ordinals identify scenarios globally."""
    try:
        groups = _index(rows)
        return {
            "schema": "ctx47.comparison.v1",
            "overall": _block(list(groups.values())),
            "by_domain": {domain: _block([group]) for domain, group in groups.items()},
        }
    except (KeyError, TypeError, OverflowError, ValueError):
        raise ValueError("Invalid CTX47 comparison grid or telemetry") from None
