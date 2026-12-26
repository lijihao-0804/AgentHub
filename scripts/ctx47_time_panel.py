"""Offline admission only. No episode data is returned to a decision path."""

from collections import Counter

from scripts.ctx44_episode_review import audit
from scripts.ctx46_long_admission import validate

_DOMAINS = ("refund", "research", "education", "memory", "ledger")
_CELLS = tuple(f"{a}_arrival_{e}_effective" for a in ("same", "split") for e in ("same", "split"))
_ACTIONS = {"answer": 4, "unknown": 2, "write": 1, "check": 1}


def _require(condition):
    if not condition:
        raise ValueError("Invalid time panel")


def _classify(episode):
    validate(episode)
    report = audit(episode)
    _require(report["steps"] == 8 and report["actions"] == _ACTIONS)
    _require(report["conflicts"] == 1 and report["misses"] == 0)
    rows, arrivals = {}, {}
    conflicts = []
    withdrawals = 0
    for turn, step in enumerate(episode["steps"], 1):
        for row in step["updates"]:
            rows[row["id"]] = row
            arrivals[row["id"]] = turn
        gold = step["gold"]
        if gold["action"] != "unknown":
            continue
        refs = gold["refs"]
        cited = [rows[key] for key in refs]
        slot = cited[0]["slot"]
        eligible = [
            r
            for r in rows.values()
            if r["object_id"] == episode["object"]
            and r["slot"] == slot
            and r["effective"] <= turn
            and r["state"] != "draft"
        ]
        highest = max(r["version"] for r in eligible)
        winners = [r for r in eligible if r["version"] == highest]
        _require(all(r in winners for r in cited))
        if any(r["state"] == "revoked" for r in winners):
            _require(len(cited) == 1 and cited[0]["state"] == "revoked")
            withdrawals += 1
            continue
        _require(len(cited) == 2 and cited[0]["value"] != cited[1]["value"])
        first, last = sorted(refs, key=arrivals.__getitem__)
        arrival = arrivals[last] - arrivals[first]
        effect = rows[last]["effective"] - rows[first]["effective"]
        conflicts.append((_CELLS[2 * bool(arrival) + bool(effect)], effect))
    _require(withdrawals == len(conflicts) == 1)
    return conflicts[0]


def _panel(episodes):
    _require(type(episodes) is list and len(episodes) == 40)
    families = set()
    matrix = {domain: Counter() for domain in _DOMAINS}
    directions = {domain: Counter() for domain in _DOMAINS}
    for episode in episodes:
        cell, effect = _classify(episode)
        family, domain = episode["family"], episode["domain"]
        _require(family not in families)
        families.add(family)
        matrix[domain][cell] += 1
        if cell == "split_arrival_split_effective":
            directions[domain]["later" if effect > 0 else "earlier"] += 1
    for domain in _DOMAINS:
        _require(matrix[domain] == dict.fromkeys(_CELLS, 2))
        _require(directions[domain] == {"later": 1, "earlier": 1})
    n = len(families)
    return {
        "domains": len(matrix),
        "episodes": n,
        "families": n,
        "turns": n * 8,
        "conflicts": n,
        "withdrawals": n,
        "answers": n * 4,
        "matrix": {d: {cell: matrix[d][cell] for cell in _CELLS} for d in _DOMAINS},
        "directions": {d: dict(directions[d]) for d in _DOMAINS},
    }


def validate_panel(episodes) -> dict:
    """Validate the entire batch before running any arm. Report only public counts."""
    try:
        return _panel(episodes)
    except (ValueError, TypeError, KeyError, IndexError, StopIteration, OverflowError):
        pass
    raise ValueError("Invalid time panel")
