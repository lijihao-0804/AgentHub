"""Offline CTX46 long-session metrics. Inputs follow CTX45 with candidate as arm 2.

A repeated loss means zero all-eight passes in three runs of one episode.
Episode order within a domain has no temporal meaning. Each failed trajectory
contributes exactly one earliest stage, even if a later check is unreachable.
At risk means passing every prior turn, including for the repeated-loss subset
(selected retrospectively). These counts describe failures, not their causes.
"""

from collections import Counter

from scripts import ctx45_long_metrics as legacy

_ARMS = ("baseline", "candidate")


def _first_errors(sessions):
    first = Counter()
    for session in sessions:
        for row in session:
            if not row["passed"]:
                first[row["turn"], legacy._stage(row)] += 1
                break
    remaining = len(sessions)
    turns = {}
    for turn in legacy._TURNS:
        stages = {k: first[turn, k] for k in legacy._STAGES if k != "pass"}
        count = sum(stages.values())
        turns[str(turn)] = {"at_risk": remaining, "failed": count, "by_stage": stages}
        remaining -= count
    return {"trajectories": len(sessions), "failed": first.total(), "by_turn": turns}


def _block(group):
    result = legacy._block(group, arms=_ARMS)
    for i, arm in enumerate(_ARMS):
        sessions = [pair[i] for pair in group]
        wins = Counter(s[0]["ordinal"] for s in sessions if all(r["passed"] for r in s))
        losses = [s for s in sessions if not wins[s[0]["ordinal"]]]
        result[arm]["first_error_audit"] = {
            "all": _first_errors(sessions),
            "episodes": result[arm]["episodes"],
            "zero_pass_episodes": len(losses) // 3,
            "zero_pass": _first_errors(losses),
        }
    return result


def summarize(rows: list[dict]) -> dict:
    """Require five domains × four episodes × three runs × eight turns × two arms."""
    try:
        groups = legacy._index(rows, per_domain=4, arms=_ARMS)
        return {
            "schema": "ctx46.long.v1",
            "overall": _block([pair for group in groups.values() for pair in group]),
            "by_domain": {domain: _block(group) for domain, group in groups.items()},
        }
    except (KeyError, OverflowError, ValueError) as exc:
        raise ValueError("Invalid CTX46 long-session grid or telemetry") from exc
