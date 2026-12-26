"""Offline, paired CTX46 diagnostics. Only fixed labels and counts leave.

History means the prior decision tokens consumed by ctx44_session plus the
incoming receipt on the check turn. It does not imply identical prompts or
prior correctness. Subgroups are observational and selected after treatment.
An answer on a conflict is a proxy for choosing a side: telemetry has no
answer text. Blocking overlaps proposals and never earns a pass.
"""

from packages.agent_runtime.context.evidence_identity import resolve
from scripts.ctx46_long_admission import validate
from scripts.ctx46_long_metrics import _ARMS

from scripts import ctx45_long_metrics as legacy

_BUCKETS = ("conflict", "withdrawn", "joint", "single", "write", "check", "missing")


def _plan(episode):
    # Admission verifies all routes, including two different winning values
    # for any cited conflict, and rejects stale or redundant gap witnesses.
    validate(episode)
    records = {}
    scope = dict(workspace="audit", actor="local")
    plan = []
    for turn, step in enumerate(episode["steps"], 1):
        for update in step["updates"]:
            records[update["id"]] = {**scope, **{k: v for k, v in update.items() if k != "text"}}
        gold = step["gold"]
        action = gold["action"]
        if action in ("write", "check"):
            bucket = action
        else:
            state = resolve(
                list(records.values()), **scope, object_id=episode["object"], as_of=turn
            )
            cited = {records[key]["slot"] for key in gold["refs"]}
            if action == "answer":
                bucket = "joint" if len(cited) > 1 else "single"
            elif cited.intersection(state["conflicts"]):
                # For several required blockers, a proven conflict takes precedence.
                bucket = "conflict"
            elif cited.intersection(state["withdrawn"]):
                bucket = "withdrawn"
            else:
                bucket = "missing"
        plan.append((action, bucket))
    return plan


def _cell():
    return {
        "pairs": 0,
        "gained": 0,
        "lost": 0,
        "both": 0,
        "neither": 0,
        **{
            arm: dict.fromkeys(
                (
                    "passed",
                    "failed",
                    "unknown",
                    "answer",
                    "blocked",
                    "answer_blocked",
                    "invalid",
                    "unreachable",
                ),
                0,
            )
            for arm in _ARMS
        },
    }


def _add(cell, left, right):
    cell["pairs"] += 1
    outcome = ("neither", "lost", "gained", "both")[int(left["passed"]) + 2 * int(right["passed"])]
    cell[outcome] += 1
    for row in (left, right):
        arm = cell[row["arm"]]
        arm["passed"] += row["passed"]
        arm["failed"] += not row["passed"]
        arm["unknown"] += row["action"] == "unknown"
        arm["answer"] += row["action"] == "answer"
        arm["blocked"] += row["blocked"]
        arm["answer_blocked"] += row["blocked"] and row["action"] == "answer"
        arm["invalid"] += row["action"] == "invalid"
        arm["unreachable"] += not row["reachable"]


def _prior(row):
    return "blocked" if row["rejected"] else row["action"]


def _block(group, episodes, plans):
    result = {
        label: {name: _cell() for name in ("all", "same_history", "diverged")} for label in _BUCKETS
    }
    for left, right in group:
        q = left[0]["ordinal"]
        same = True
        for i, (a, b) in enumerate(zip(left, right, strict=True)):
            action, bucket = plans[q][i]
            # The original index already requires matching arms and repetitions.
            if a["domain"] != episodes[q]["domain"] or a["expected_action"] != action:
                raise ValueError("Episode and measurement disagree")
            if action == "check":
                same &= (left[i - 1]["status"] == "pending") == (
                    right[i - 1]["status"] == "pending"
                )
            _add(result[bucket]["all"], a, b)
            _add(result[bucket]["same_history" if same else "diverged"], a, b)
            # Update AFTER counting this turn. A later match cannot repair a prefix.
            same &= _prior(a) == _prior(b)
    return result


def summarize(episodes: list[dict], rows: list[dict]) -> dict:
    """Require the full ordinal-ordered episode list and unordered 960-row grid."""
    if type(episodes) is not list or len(episodes) != 20:
        raise ValueError("Expected 20 CTX46 episodes")
    try:
        groups = legacy._index(rows, per_domain=4, arms=_ARMS)
        plans = [_plan(episode) for episode in episodes]
        by_domain = {d: _block(group, episodes, plans) for d, group in groups.items()}
        return {
            "schema": "ctx46.long_audit.v1",
            "overall": _block([pair for g in groups.values() for pair in g], episodes, plans),
            "by_domain": by_domain,
        }
    except (KeyError, OverflowError, TypeError, ValueError) as exc:
        raise ValueError("Invalid CTX46 long audit inputs") from exc
