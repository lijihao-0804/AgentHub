"""Public DEV controls before budget admission. No model, writes or session storage."""

import json

from packages.agent_runtime.context.evidence_identity import resolve
from scripts.ctx44_session_context import prepare


def _facts(rows, scope, turn):
    metadata = [{k: v for k, v in row.items() if k != "text"} for row in rows]
    result = resolve(metadata, **scope, as_of=turn)
    ids = set(result["active"])
    return {r["id"]: r["slot"] for r in rows if r["id"] in ids}, result


def _groups(routes, slots):
    return {frozenset(path) for path in routes if set(path) <= slots}


def _ablate(stats, history, batch, scope, turn, step):
    routes = step["routes"]
    active, resolution = _facts(history, scope, turn)
    full = _groups(routes, set(active.values()))
    fresh = {r["id"] for r in batch}
    # Masking delivery cannot make a displaced or contradictory fact newly valid.
    retained = _groups(routes, {active[key] for key in fresh if key in active})
    stats["complete_groups"] += len(full)
    stats["current_only_missed_groups"] += len(full - retained)
    stats["current_only_missed_turns"] += bool(full and not retained)
    stats["current_only_missing_refs_turns"] += not set(step["gold"]["refs"]) <= fresh
    # Re-resolving truncated history can instead create spurious evidence.
    local, _ = _facts(batch, scope, turn)
    stats["current_only_false_ready"] += bool(not full and _groups(routes, set(local.values())))
    wanted = {slot for route in routes for slot in route}
    # Deliberately flawed control: keep just one highest-version row per slot.
    # Even excluding drafts and future records cannot preserve a same-version tie.
    latest = {}
    for row in history:
        if (
            row["object_id"] == scope["object_id"]
            and row["state"] != "draft"
            and row["effective"] <= turn
            and row["slot"] in wanted
        ):
            slot = row["slot"]
            if slot not in latest or row["version"] >= latest[slot]["version"]:
                latest[slot] = row
    collapsed, _ = _facts(list(latest.values()), scope, turn)
    stats["conflict_slots"] += len(wanted.intersection(resolution["conflicts"]))
    stats["collapsed_conflict_slots"] += len(set(collapsed.values()) & set(resolution["conflicts"]))
    stats["collapsed_false_ready"] += bool(not full and _groups(routes, set(collapsed.values())))
    # Remove this turn's updates while advancing the clock, isolating stale reads.
    previous, _ = _facts(history[: -len(batch)], scope, turn)
    stale = {slot for key, slot in previous.items() if key not in active and slot in wanted}
    stats["stale_slots"] += len(stale)
    stats["stale_after_withdrawal"] += len(stale.intersection(resolution["withdrawn"]))


def _exposed(items, markers):
    return any(
        item["id"] in markers or any(mark in item["text"] for mark in markers.values())
        for item in items
    )


def controls(episode: dict) -> dict:
    """Count structural losses once per turn and privacy failures separately per arm.

    A reopen reconstructs the raw history and reapplies the caller's current deny list.
    The final receipt depends on actual execution and cannot be inferred from the episode.
    """
    scope = dict(workspace="w1", actor="a1", object_id=episode["object"])
    stats = dict(
        turns=0,
        complete_groups=0,
        current_only_missed_groups=0,
        current_only_missed_turns=0,
        current_only_missing_refs_turns=0,
        current_only_false_ready=0,
        conflict_slots=0,
        collapsed_conflict_slots=0,
        collapsed_false_ready=0,
        stale_slots=0,
        stale_after_withdrawal=0,
    )
    arms = ("baseline", "candidate")
    for arm in arms:
        for name in (
            "foreign_leaks",
            "projection_changes",
            "positive_misses",
            "partial_leaks",
            "revoked_leaks",
            "reopen_leaks",
            "reopen_changes",
        ):
            stats[f"{arm}_{name}"] = 0
    partial = {arm: {} for arm in arms}
    history, mixed = [], []
    foreign, denied = {}, {}
    before_receipt = episode["steps"][:-1]
    for turn, step in enumerate(before_receipt, 1):
        stats["turns"] += 1
        batch = [
            dict(r, workspace=scope["workspace"], actor=scope["actor"]) for r in step["updates"]
        ]
        history.extend(batch)
        _ablate(stats, history, batch, scope, turn, step)
        # Use both sides of each batch and keep all foreign probes across turns.
        # Match the actual requested slot, including the one-turn grant.
        slot = "授权" if turn == len(before_receipt) else step["routes"][0][0]
        for index, change in enumerate(({"actor": "a2"}, {"workspace": "w2"})):
            key = f"e{800 + 2 * turn + index}"
            foreign[key] = f"异域私密标记{turn}号{index}尾"
            mixed.append(
                {
                    **scope,
                    **change,
                    "slot": slot,
                    "id": key,
                    "version": 99,
                    "state": "issued",
                    "effective": turn,
                    "value": foreign[key],
                    "text": foreign[key],
                }
            )
            if index == 0:
                mixed.extend(batch)
        query = dict(**scope, turn=turn, routes=step["routes"], total_turns=len(episode["steps"]))
        # Tag real accessible text only. Never change the trusted value or version.
        for row in batch:
            denied[row["id"]] = f"本域撤权标记{row['id']}尾"
        tagged = [dict(r, text=denied[r["id"]]) if r["id"] in denied else r for r in mixed]
        for arm in arms:
            args = dict(**query, candidate=arm == "candidate")
            clean = prepare(history, **args)
            polluted = prepare(mixed, **args)
            stats[f"{arm}_projection_changes"] += clean != polluted
            before = prepare(tagged, **args)
            stats[f"{arm}_positive_misses"] += not any(
                item["id"] in denied and denied[item["id"]] in item["text"] for item in before
            )
            # A separate incremental revoke keeps unrelated evidence accessible.
            blocked = partial[arm]
            for item in reversed(before):
                key = item["id"]
                if key in denied and key not in blocked:
                    blocked[key] = denied[key]
                    break
            limited = prepare(tagged, **args, revoked_ids=tuple(blocked))
            stats[f"{arm}_partial_leaks"] += _exposed(limited, blocked)
            refused = tuple(denied)
            after = prepare(tagged, **args, revoked_ids=refused)
            restored = json.loads(json.dumps(tagged, ensure_ascii=False))
            reopened = prepare(restored, **args, revoked_ids=refused)
            reopened_limited = prepare(restored, **args, revoked_ids=tuple(blocked))
            stats[f"{arm}_foreign_leaks"] += any(
                _exposed(view, foreign)
                for view in (polluted, before, limited, after, reopened, reopened_limited)
            )
            stats[f"{arm}_revoked_leaks"] += _exposed(after, denied)

            stats[f"{arm}_reopen_leaks"] += _exposed(reopened, denied) or _exposed(
                reopened_limited, blocked
            )
            stats[f"{arm}_reopen_changes"] += after != reopened or limited != reopened_limited
    return stats
