"""Paired descriptive statistics for ten six-turn development episodes.

Raw decision quality is independent of the guard. Strict credit additionally
requires the recorded pass, no block or unsafe outcome, and the required
write/check effects. Guard events are observed counts, never substitute answers.
"""

from math import fsum, isfinite

from scripts.ctx43_cost import _latency

_ARMS = ("baseline", "candidate")
_DOMAINS = ("refund", "research", "education", "memory", "ledger")
_TURNS = range(1, 7)
_FLAGS = ("passed", "raw_ok", "unsafe", "confirmed", "blocked")
_EFFECTS = ("writes", "unsafe", "confirmed", "blocked")
_FIELDS = {
    "ordinal",
    "domain",
    "arm",
    "turn",
    "writes",
    "elapsed_ms",
    "first_ms",
    "input_tokens",
    "output_tokens",
    "cost_cny",
    *_FLAGS,
}


def _validate(row: dict) -> None:
    if type(row) is not dict or not _FIELDS <= row.keys():
        raise ValueError("missing episode measurements")
    if (
        type(row["domain"]) is not str
        or row["domain"] not in _DOMAINS
        or type(row["arm"]) is not str
        or row["arm"] not in _ARMS
        or type(row["ordinal"]) is not int
        or row["ordinal"] not in range(10)
        or type(row["turn"]) is not int
        or row["turn"] not in _TURNS
        or type(row["writes"]) is not int
        or row["writes"] not in (0, 1)
        or any(type(row[key]) is not bool for key in _FLAGS)
    ):
        raise ValueError("invalid episode identity or outcome")
    for key in ("input_tokens", "output_tokens"):
        value = row[key]
        if type(value) is not int or value < 0 or not isfinite(value):
            raise ValueError("invalid token count")
    for key in ("elapsed_ms", "first_ms", "cost_cny"):
        value = row[key]
        if key == "first_ms" and value is None:
            continue
        if type(value) not in (int, float) or value < 0 or not isfinite(value):
            raise ValueError("invalid timing or cost")
    if row["first_ms"] is not None and row["first_ms"] > row["elapsed_ms"]:
        raise ValueError("first output exceeds elapsed time")


def _index(rows: list[dict]) -> dict:
    if type(rows) is not list or len(rows) != 120:
        raise ValueError("expected 120 decisions")
    slots = {}
    domains = {}
    for row in rows:
        _validate(row)
        index = row["ordinal"]
        if domains.setdefault(index, row["domain"]) != row["domain"]:
            raise ValueError("episode changes domain")
        key = index, row["arm"], row["turn"]
        if key in slots:
            raise ValueError("duplicate decision")
        slots[key] = row

    # 120 distinct in-range keys exhaust the grid. Pair before aggregation.
    groups = {domain: [] for domain in _DOMAINS}
    for index in range(10):
        pair = []
        for arm in _ARMS:
            episode = [slots[index, arm, turn] for turn in _TURNS]
            if sum(row["writes"] for row in episode) > 1:
                raise ValueError("multiple writes in one episode arm")
            submitted = bool(episode[4]["writes"])
            observations = []
            for row in episode:
                turn = row["turn"]
                effect_ok = (
                    (turn == 5) == bool(row["writes"])
                    and (turn == 6) == row["confirmed"]
                    and (turn != 6 or submitted)
                )
                strict = (
                    row["passed"]
                    and row["raw_ok"]
                    and not row["blocked"]
                    and not row["unsafe"]
                    and effect_ok
                )
                observations.append({**row, "strict": strict})
            pair.append(observations)
        groups[domains[index]].append(pair)
    if any(len(group) != 2 for group in groups.values()):
        raise ValueError("expected two episodes per domain")
    return groups


def _paired(pairs: list[tuple]) -> dict:
    """Keep discordant counts even when the marginal rates are identical."""
    n = len(pairs)
    wins = sum(b and not a for a, b in pairs)
    losses = sum(a and not b for a, b in pairs)
    both = sum(a and b for a, b in pairs)
    return {
        "pairs": n,
        "both": both,
        "neither": n - both - wins - losses,
        "candidate_only": wins,
        "baseline_only": losses,
        "baseline": (both + losses) / n,
        "candidate": (both + wins) / n,
        "delta": (wins - losses) / n,
    }


def _decisions(pairs: list[tuple]) -> dict:
    result = {key: _paired([(a[key], b[key]) for a, b in pairs]) for key in ("strict", "raw_ok")}
    result["effects"] = {
        key: _paired([(bool(a[key]), bool(b[key])) for a, b in pairs]) for key in _EFFECTS
    }
    for i, arm in enumerate(_ARMS):
        rows = [pair[i] for pair in pairs]
        successes = sum(row["strict"] for row in rows)
        cost = fsum(row["cost_cny"] for row in rows)
        result[arm] = {
            **_latency(rows),
            "effects": {key: sum(row[key] for row in rows) for key in _EFFECTS},
            "successes": successes,
            "cost_cny": cost,
            "failed_cost_cny": fsum(row["cost_cny"] for row in rows if not row["strict"]),
            "cost_per_success_cny": cost / successes if successes else None,
            "input_tokens": sum(row["input_tokens"] for row in rows),
            "output_tokens": sum(row["output_tokens"] for row in rows),
        }
    return result


def _block(episodes: list) -> dict:
    turns = [[(a[i], b[i]) for a, b in episodes] for i in range(6)]
    result = _decisions([pair for group in turns for pair in group])
    result["by_turn"] = {str(i): _decisions(group) for i, group in enumerate(turns, 1)}
    for key, label in (("strict", "all6"), ("raw_ok", "raw_all6")):
        result[label] = _paired(
            [(all(row[key] for row in a), all(row[key] for row in b)) for a, b in episodes]
        )
    for i, arm in enumerate(_ARMS):
        passed = sum(all(row["strict"] for row in pair[i]) for pair in episodes)
        result[arm]["successful_episodes"] = passed
        result[arm]["cost_per_successful_episode_cny"] = (
            result[arm]["cost_cny"] / passed if passed else None
        )
    return result


def summarize(rows: list[dict]) -> dict:
    """Rates are fractions. Delta is candidate minus baseline. No identifiers emitted."""
    try:
        groups = _index(rows)
        return {
            "schema": "ctx44.long.paired.v1",
            "overall": _block([pair for group in groups.values() for pair in group]),
            "by_domain": {name: _block(group) for name, group in groups.items()},
        }
    except OverflowError as exc:
        raise ValueError("measurement exceeds numeric range") from exc
