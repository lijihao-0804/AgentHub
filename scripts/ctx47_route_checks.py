"""Offline checks on the full eight-turn CTX47 grid, independent of short trials.

Checks accounting consistency, not provenance. Verify trusted pins and durable
effects separately with audit_session before admitting rows. CNY is the
gateway estimate, not a supplier invoice. All attempts enter each arm's cost.
"""

from math import fsum

from scripts.ctx43_cost import _latency, usage_row
from scripts.ctx44_session import RESERVE, WINDOW
from scripts.ctx45_long_reconcile import _HASH, _REF
from scripts.ctx47_comparison import _index
from scripts.ctx47_semantic_audit import validate_row
from scripts.ctx47_session_audit import validate_routes

_FIELDS = frozenset(
    """
    ordinal domain arm rep turn passed raw_ok reachable action action_ok available
    minimal rejected writes unsafe confirmed blocked status elapsed_ms first_ms wire
    request_hash history_count visible_count model_ms cost_cny input_tokens
    output_tokens cached_tokens invalid_reason conflicting_action expected_action
    value_ok refs_ok missing extra delivered route delivery_binding semantic
    proposal_action proposal_pass proposal_refs
""".split()
)


def _require(ok):
    if not ok:
        raise ValueError("Invalid CTX47 route accounting")


def _meter(row):
    validate_row(row)
    _require(row.keys() == _FIELDS and all(type(k) is str for k in row))
    _require(all(type(row[k]) is bool for k in ("missing", "extra", "delivered")))
    fault = row["conflicting_action"]
    if row["invalid_reason"] in ("empty_answer", "nonempty_value"):
        _require(type(fault) is str and fault in ("answer", "unknown", "deny", "write", "check"))
        _require((fault == "answer") == (row["invalid_reason"] == "empty_answer"))
    else:
        _require(fault is None)
    _require(_HASH.fullmatch(row["request_hash"]))
    if row["action"] == "invalid":
        _require(not row["missing"] and not row["extra"])
    else:
        _require(row["refs_ok"] == (row["delivered"] and not row["missing"] and not row["extra"]))
    if row["arm"] == "baseline":
        _require(row["route"] == "model" and row["semantic"] == "bypass")
    if row["route"] == "model":
        _require(row["output_tokens"] <= RESERVE)
        _require(row["input_tokens"] + row["output_tokens"] <= WINDOW)
        cost = usage_row(
            estimated=0,
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cached_tokens=row["cached_tokens"],
            first_ms=row["first_ms"],
            elapsed_ms=row["elapsed_ms"],
        )["cost_cny"]
        _require(row["cost_cny"] == cost)


def _session(session, owners, identifiers):
    validate_routes(session)
    tag = None
    for row in session:
        _meter(row)
        for key in ("wire", "delivery_binding"):
            ref = row[key]
            _require(type(ref) is str)
            match = _REF.fullmatch(ref)
            _require(match and ref not in identifiers)
            identifiers.add(ref)
            if tag is None:
                tag = match[1]
                _require(tag not in owners)
                owners.add(tag)
            _require(match[1] == tag)
        route, turn, action = row["route"], row["turn"], row["action"]
        if route == "conflict":
            _require(turn <= 6 and action == "unknown")
        elif route == "local":
            if turn <= 6:
                _require(action in ("answer", "unknown"))
            else:
                write = session[6]
                _require(turn == 8 and action == "check" and row["reachable"])
                _require(write["writes"] == 1 and write["status"] == "pending")
    return fsum(r["elapsed_ms"] for r in session)


def _distribution(values):
    return _latency([dict(elapsed_ms=v, first_ms=None) for v in values])["elapsed_ms"]


def _arm(sessions, durations):
    rows = [r for session in sessions for r in session]
    successes = sum(all(r["passed"] for r in s) for s in sessions)
    cost = fsum(r["cost_cny"] for r in rows)
    routes = {k: sum(r["route"] == k for r in rows) for k in ("model", "local", "conflict")}
    return {
        "sessions": len(sessions),
        "turns": len(rows),
        "routes": routes,
        "model_calls": routes["model"],
        "non_model": routes["local"] + routes["conflict"],
        "input_tokens": sum(r["input_tokens"] for r in rows),
        "output_tokens": sum(r["output_tokens"] for r in rows),
        "cached_tokens_observed": sum(r["cached_tokens"] or 0 for r in rows),
        "cache_missing": sum(r["cached_tokens"] is None for r in rows),
        "elapsed_ms": _distribution(durations),
        "all8": successes,
        "cost_cny": cost,
        "cost_per_success_cny": cost / successes if successes else None,
    }


def summarize(rows: list[dict]) -> dict:
    """Pair by ordinal and repetition. Delta quantiles use within-pair differences."""
    try:
        groups = _index(rows)
        pairs = [pair for group in groups.values() for pair in group]
        owners, identifiers = set(), set()
        times = [[], []]
        for pair in pairs:
            for i, session in enumerate(pair):
                times[i].append(_session(session, owners, identifiers))
        delta = [b - a for a, b in zip(*times, strict=True)]
        return {
            "schema": "ctx47.route_checks.v1",
            "sessions": len(owners),
            "turns": len(rows),
            "baseline": _arm([p[0] for p in pairs], times[0]),
            "candidate": _arm([p[1] for p in pairs], times[1]),
            "paired": {"pairs": len(pairs), "candidate_minus_baseline_ms": _distribution(delta)},
        }
    except (ValueError, KeyError, TypeError, OverflowError):
        pass
    raise ValueError("Invalid CTX47 route accounting")
