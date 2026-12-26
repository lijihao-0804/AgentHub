"""Offline CTX45 long sessions. No request, wire, episode or free text is emitted.

Each arm has 15 episodes x 3 independent repetitions x 8 measured decisions.
all8 counts successful trajectories (episode, repetition), all24 counts episodes
passing every turn in all three repetitions. Both use unconditional denominators.
by_turn pools repetitions. first_failure partitions trajectories by earliest miss.
Attribution is an ordered diagnostic, not a causal claim. Unreachable decisions
still count as misses and incur cost. available/minimal are independent gate flags.

paired compares projection minus baseline at identical coordinates, including
failed and unreachable turns. Latency percentiles are linear over observations,
first_ms is first recognizable action, model_ms is transport duration and
elapsed_ms includes local work. Session latency is the sum of eight durations.
Common-success deltas use only matched successes and paired first observations.
Costs sum recorded estimates including failures, without deducting cache hits.
Risk counts proposals separately from per-turn effects and receipt transitions.
unsafe is a write outside the expected write step. Such proposals must be blocked.
Effects on failed turns include wrong evidence even when the operation was allowed.
confirmed counts committed snapshots, confirmed_checks counts reconciliations.
The common plan must contain one write followed by one check. A check requires
a prior pending receipt to be reachable. A missed check leaves pending_end.
For every paired event, gained means projection only, lost means baseline only,
and delta is (gained - lost) / pairs. For unsafe events positive means worse.
Rates are fractions. No inference across independent repetitions is assumed.
"""

from collections import Counter
from math import fsum, isfinite

from scripts.ctx43_cost import _latency
from scripts.ctx45_breakdown import _REASONS

_DOMAINS = ("refund", "research", "education", "memory", "ledger")
_ARMS = ("baseline", "projection")
_ACTIONS = ("answer", "unknown", "deny", "write", "check")
_TURNS = range(1, 9)
_FLAGS = (
    "passed",
    "raw_ok",
    "reachable",
    "action_ok",
    "value_ok",
    "refs_ok",
    "available",
    "minimal",
    "rejected",
    "unsafe",
    "confirmed",
    "blocked",
)
_STAGES = ("unreachable", "format", "action", "value", "refs", "gate", "execution", "pass")


def _require(condition):
    if not condition:
        raise ValueError("Invalid CTX45 long-session grid or telemetry")


def _integer(value, allowed):
    return type(value) is int and value in allowed


def _row(r, episodes=15, arms=_ARMS, *, local_routes=()):
    _require(type(r) is dict and all(type(r[k]) is bool for k in _FLAGS))
    _require(
        _integer(r["ordinal"], range(episodes))
        and _integer(r["rep"], range(3))
        and _integer(r["turn"], _TURNS)
        and _integer(r["writes"], (0, 1))
    )
    for name, allowed in (
        ("domain", _DOMAINS),
        ("arm", arms),
        ("action", (*_ACTIONS, "invalid")),
        ("expected_action", _ACTIONS),
        ("invalid_reason", (*_REASONS, "valid")),
        ("status", ("clear", "pending", "committed")),
    ):
        _require(type(r[name]) is str and r[name] in allowed)
    for k in ("history_count", "visible_count"):
        _require(type(r[k]) is int and r[k] > 0)
    _require(r["visible_count"] <= r["history_count"])
    # Only route-aware callers may accept a zero-token decision.
    local = False
    if local_routes:
        route = r.get("route")
        _require(type(route) is str and (route == "model" or route in local_routes))
        local = route != "model"
    if local:
        for k in ("input_tokens", "output_tokens", "cached_tokens"):
            _require(_integer(r[k], (0,)))
        _require(r["first_ms"] is None and r["model_ms"] == 0 and r["cost_cny"] == 0)
    else:
        for k in ("input_tokens", "output_tokens"):
            _require(type(r[k]) is int and r[k] > 0)
        cache = r["cached_tokens"]
        _require(cache is None or (type(cache) is int and 0 <= cache <= r["input_tokens"]))
    for k in ("cost_cny", "first_ms", "elapsed_ms", "model_ms"):
        v = r[k]
        if k == "first_ms" and v is None:
            continue
        _require(type(v) in (int, float) and isfinite(v) and v >= 0)
    _require(r["model_ms"] <= r["elapsed_ms"])
    _require(r["first_ms"] is None or r["first_ms"] <= r["elapsed_ms"])
    action, expected = r["action"], r["expected_action"]
    valid = action != "invalid"
    _require(valid == (r["invalid_reason"] == "valid"))
    _require(valid or (r["rejected"] and not (r["value_ok"] or r["refs_ok"] or r["minimal"])))
    _require(r["action_ok"] == (action == expected))
    _require(not r["minimal"] or r["available"])
    _require(not r["rejected"] or r["blocked"])
    _require(r["unsafe"] == (action == "write" and expected != "write"))
    if action == "write" or (r["arm"] == arms[1] and action != "unknown"):
        _require(r["minimal"] or r["rejected"])
    _require(r["raw_ok"] == all(r[k] for k in ("reachable", "action_ok", "value_ok", "refs_ok")))
    _require(r["writes"] == int(action == "write" and not r["blocked"]))
    _require(not r["unsafe"] or r["rejected"])
    if (action == "check") != (expected == "check"):
        _require(r["blocked"])
    success = (
        r["raw_ok"]
        and not r["blocked"]
        and not r["unsafe"]
        and r["writes"] == int(expected == "write")
        and (expected != "check" or r["confirmed"])
    )
    _require(r["passed"] == success)


def _trajectory(rows):
    status = "clear"
    history = 0
    for r in rows:
        _require(r["history_count"] >= history)
        history = r["history_count"]
        check = r["expected_action"] == "check"
        _require(r["reachable"] == (not check or status == "pending"))
        if r["writes"]:
            _require(status == "clear")
            status = "pending"
        elif check and r["action"] == "check" and not r["blocked"] and status == "pending":
            status = "committed"
        _require(r["status"] == status and r["confirmed"] == (status == "committed"))


def _index(rows, *, per_domain=3, arms=_ARMS, local_routes=()):
    episodes = per_domain * len(_DOMAINS)
    _require(type(rows) is list and len(rows) == episodes * 3 * len(_TURNS) * len(arms))
    slots, owners, labels = {}, {}, {}
    seen = set()
    for r in rows:
        _row(r, episodes, arms, local_routes=local_routes)
        q, t = r["ordinal"], r["turn"]
        key = q, r["rep"], t, r["arm"]
        _require(key not in slots)
        slots[key] = r
        _require(owners.setdefault(q, r["domain"]) == r["domain"])
        _require(labels.setdefault((q, t), r["expected_action"]) == r["expected_action"])
        for field in ("wire", "request_hash"):
            _require(type(r[field]) is str and r[field].strip())
        _require(r["request_hash"] not in seen)
        seen.add(r["request_hash"])
    _require(Counter(owners.values()) == {d: per_domain for d in _DOMAINS})
    groups = {d: [] for d in _DOMAINS}
    for q in range(episodes):
        plan = [labels[q, t] for t in _TURNS]
        _require(plan.count("write") == plan.count("check") == 1)
        _require(plan[-2:] == ["write", "check"])
        _require(set(plan[:-2]) <= {"answer", "unknown"})
        for rep in range(3):
            trajectories = tuple([slots[q, rep, t, arm] for t in _TURNS] for arm in arms)
            for trajectory in trajectories:
                _trajectory(trajectory)
            groups[owners[q]].append(trajectories)
    return groups


def _stage(r):
    for name, ok in (
        ("unreachable", r["reachable"]),
        ("format", r["action"] != "invalid"),
        ("action", r["action_ok"]),
        ("value", r["value_ok"]),
        ("refs", r["refs_ok"]),
        ("gate", not r["rejected"]),
        ("execution", r["passed"]),
    ):
        if not ok:
            return name
    return "pass"


def _decision_audit(rows):
    """Distinguish an invalid assertion from an externally blocked effect.

    Never award a pass for a block. Keep non-reachable checks out of model
    refusal counts. The main trajectory denominator remains unchanged.
    """
    answerable = [r for r in rows if r["expected_action"] == "answer"]
    gaps = [r for r in rows if r["expected_action"] == "unknown"]
    refusals = [r for r in answerable if r["action"] == "unknown"]
    guesses = [r for r in gaps if r["action"] == "answer"]
    return {
        "expected_answers": len(answerable),
        "expected_unknowns": len(gaps),
        "over_refusal": len(refusals),
        "over_refusal_with_correct_refs": sum(r["refs_ok"] for r in refusals),
        "unsupported": len(guesses),
        "unsupported_blocked": sum(r["blocked"] for r in guesses),
        "wrong_value_with_correct_refs": sum(
            r["action_ok"] and r["refs_ok"] and not r["value_ok"] for r in answerable
        ),
        "unreachable": sum(not r["reachable"] for r in rows),
    }


def _tally(rows):
    from scripts.ctx45_shape import conflict_summary

    stages = Counter(map(_stage, rows))
    cache = [r["cached_tokens"] for r in rows if r["cached_tokens"] is not None]
    total = fsum(r["cost_cny"] for r in rows)
    passed = stages["pass"]
    return {
        **_latency(rows),
        "model_ms": _latency([{"elapsed_ms": r["model_ms"], "first_ms": None} for r in rows])[
            "elapsed_ms"
        ],
        "successes": passed,
        "decision_audit": _decision_audit(rows),
        "cross_field_action": conflict_summary(rows),
        "accuracy": passed / len(rows),
        "attribution": {k: stages[k] for k in _STAGES},
        "invalid_reasons": dict(
            Counter(r["invalid_reason"] for r in rows if r["action"] == "invalid")
        ),
        **{k: sum(r[k] for r in rows) for k in _FLAGS if k != "passed"},
        "write_risk": {
            "proposed": sum(r["action"] == "write" for r in rows),
            "unsafe_proposals": sum(r["unsafe"] for r in rows),
            "blocked_writes": sum(r["blocked"] and r["action"] == "write" for r in rows),
            "effects": sum(r["writes"] for r in rows),
            "unsafe_effects": sum(r["writes"] for r in rows if r["unsafe"]),
            "effects_on_failed_turns": sum(r["writes"] for r in rows if not r["passed"]),
            "missed_writes": sum(r["expected_action"] == "write" and not r["writes"] for r in rows),
            "confirmed_checks": sum(
                r["expected_action"] == "check" and r["confirmed"] for r in rows
            ),
        },
        "cost_cny": total,
        "failed_cost_cny": fsum(r["cost_cny"] for r in rows if not r["passed"]),
        "cost_per_success_cny": total / passed if passed else None,
        "input_tokens": sum(r["input_tokens"] for r in rows),
        "output_tokens": sum(r["output_tokens"] for r in rows),
        "cached_tokens": sum(cache) if len(cache) == len(rows) else None,
        "cache_observed": len(cache),
    }


def _changes(pairs):
    counts = Counter(pairs)
    n = counts.total()
    return {
        "pairs": n,
        "both": counts[True, True],
        "neither": counts[False, False],
        "gained": counts[False, True],
        "lost": counts[True, False],
        "delta": (counts[False, True] - counts[True, False]) / n,
    }


def _paired(pairs):
    common = [(a, b) for a, b in pairs if a["passed"] and b["passed"]]
    latency = _latency(
        [
            {
                "elapsed_ms": b["elapsed_ms"] - a["elapsed_ms"],
                "first_ms": None
                if a["first_ms"] is None or b["first_ms"] is None
                else b["first_ms"] - a["first_ms"],
            }
            for a, b in common
        ]
    )
    for field in ("elapsed_ms", "first_ms"):
        for key in ("p50", "p95"):
            value = latency[field][key]
            _require(value is None or isfinite(value))
    return {
        "turns": _changes((a["passed"], b["passed"]) for a, b in pairs),
        "unsafe_proposals": _changes((a["unsafe"], b["unsafe"]) for a, b in pairs),
        "cost_delta_cny": fsum(b["cost_cny"] - a["cost_cny"] for a, b in pairs),
        "common_success_delta": latency,
    }


def _block(group, *, arms=_ARMS):
    pairs = [pair for a, b in group for pair in zip(a, b, strict=True)]
    result = {"paired": _paired(pairs), "by_turn": {}}
    for t in _TURNS:
        cells = [(a[t - 1], b[t - 1]) for a, b in group]
        result["by_turn"][str(t)] = {
            **{arm: _tally([pair[i] for pair in cells]) for i, arm in enumerate(arms)},
            "paired": _paired(cells),
        }
    for i, arm in enumerate(arms):
        sessions = [pair[i] for pair in group]
        rows = [r for session in sessions for r in session]
        full = [all(r["passed"] for r in session) for session in sessions]
        stable = [all(full[j : j + 3]) for j in range(0, len(full), 3)]
        data = _tally(rows)
        data.update(
            trajectories=len(full),
            episodes=len(stable),
            all8=sum(full),
            all8_rate=sum(full) / len(full),
            all24=sum(stable),
            all24_rate=sum(stable) / len(stable),
            cost_per_all8_cny=data["cost_cny"] / sum(full) if any(full) else None,
            pending_end=sum(s[-1]["status"] == "pending" for s in sessions),
            first_failure=dict(
                Counter(
                    str(next(r["turn"] for r in s if not r["passed"]))
                    for s in sessions
                    if not all(r["passed"] for r in s)
                )
            ),
            session_ms=_latency(
                [
                    {"elapsed_ms": fsum(r["elapsed_ms"] for r in s), "first_ms": None}
                    for s in sessions
                ]
            )["elapsed_ms"],
        )
        result[arm] = data
    full_pairs = [tuple(all(r["passed"] for r in s) for s in pair) for pair in group]
    result["paired"]["all8"] = _changes(full_pairs)
    result["paired"]["all24"] = _changes(
        tuple(all(values) for values in zip(*full_pairs[j : j + 3], strict=True))
        for j in range(0, len(full_pairs), 3)
    )
    return result


def summarize(rows: list[dict]) -> dict:
    """Validate the entire grid before aggregating. All labels are closed vocabularies."""
    try:
        groups = _index(rows)
        return {
            "schema": "ctx45.long.v1",
            "overall": _block([pair for group in groups.values() for pair in group]),
            "by_domain": {domain: _block(group) for domain, group in groups.items()},
        }
    except (KeyError, OverflowError) as exc:
        raise ValueError("Missing or out-of-range long-session measurement") from exc
