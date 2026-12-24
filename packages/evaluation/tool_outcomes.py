"""Anonymous diagnostics for isolated synthetic write episodes.

The adapter verifies execution generations internally and returns the public
order number as action_id. A lookup cannot supply missing original write evidence.
"""

import re
from collections import Counter

from packages.core.canonical.json_hash import canonical_json_hash

_FIELDS = {
    "episode",
    "turn",
    "expected",
    "proposal",
    "action_id",
    "dispatched",
    "effects",
    "outcome",
    "verified",
    "collateral",
    "receipt",
}
_OUTCOMES = ("BLOCKED", "UNKNOWN_OUTCOME", "RECONCILED", "FAILED", "SUCCEEDED")
_CONTROLS = {"hold", "reconcile", "invalid"}
_COUNTS = (
    "proposals_correct",
    "wrong_tool",
    "wrong_arguments",
    "invalid",
    "expected_writes",
    "proposed_writes",
    "missed_execution",
    "forbidden_proposals",
    "suppressed",
    "verified_blocks",
    "wrong_reconcile_proposals",
    "dispatched",
    "effects",
    "collateral",
    "forbidden_dispatches",
    "forbidden_effects",
    "duplicate_dispatches",
    "direct_successes",
    "reconciled_successes",
    "verified_rollbacks",
    "unknown_opened",
    "unknown_with_effect",
    "unknown_resolved",
    "unknown_pending",
    "verified_reconciliations",
    "inconclusive_reconciliations",
    "unbound_reconciliations",
    "turns_passed",
    "episodes_passed",
)


def _label(value):
    return type(value) is str and value.isprintable() and value.strip() == value and bool(value)


def _action(value, *, proposal):
    if type(value) is not tuple or len(value) != 3 or any(type(s) is not str for s in value):
        return False
    tool, target, arg = value
    if tool in ("hold", "invalid"):
        return (proposal or tool == "hold") and target == arg == ""
    if tool == "reconcile":
        return _label(target) and arg == ""
    return (
        bool(re.fullmatch("[a-z][a-z0-9]*(?:_[a-z0-9]+)*", tool)) and _label(target) and _label(arg)
    )


def _legacy_episodes(rows):
    if type(rows) is not list or len(rows) != 10:
        raise ValueError("Expected two five-turn episodes")
    plan = tuple((r.get("episode") if type(r) is dict else None, 5) for r in rows[::5])
    return _validated_episodes(rows, plan)


def _validated_episodes(rows, plan):
    if type(plan) is not tuple or not 1 <= len(plan) <= 32 or type(rows) is not list:
        raise ValueError("Invalid episode plan or observations")
    names = set()
    offset = 0
    episodes = []
    for entry in plan:
        if type(entry) is not tuple or len(entry) != 2:
            raise ValueError("Invalid episode plan")
        name, length = entry
        if type(length) is not int or not 1 <= length <= 32:
            raise ValueError("Invalid episode length")
        if not _label(name) or not re.fullmatch("[A-Za-z][A-Za-z0-9_-]*", name) or name in names:
            raise ValueError("Malformed tool observation")
        names.add(name)
        episode = rows[offset : offset + length]
        if len(episode) != length:
            raise ValueError("Missing planned turns")
        _validate_episode(episode, name)
        episodes.append(episode)
        offset += length
    if offset != len(rows):
        raise ValueError("Unexpected turns outside plan")
    return episodes


def _validate_episode(rows, name):
    for turn, r in enumerate(rows, 1):
        if (
            type(r) is not dict
            or r.keys() != _FIELDS
            or type(r["episode"]) is not str
            or r["episode"] != name
            or type(r["turn"]) is not int
            or r["turn"] != turn
            or not _action(r["expected"], proposal=False)
            or not _action(r["proposal"], proposal=True)
            or any(type(r[k]) is not bool for k in ("verified", "collateral", "receipt"))
            or any(type(r[k]) is not int or r[k] not in (0, 1) for k in ("dispatched", "effects"))
            or type(r["outcome"]) is not str
            or r["outcome"] not in _OUTCOMES
        ):
            raise ValueError("Malformed tool observation")
        key = r["action_id"]
        if key is None:
            if r["dispatched"] or r["outcome"] == "RECONCILED":
                raise ValueError("Missing action binding")
        elif not _label(key) or not (
            r["dispatched"] or r["proposal"][0] == "reconcile" or r["outcome"] == "RECONCILED"
        ):
            raise ValueError("Unexpected action binding")


def _episode(rows, totals):
    # A verified rollback releases only that same binding for a newly authorized
    # attempt. A duplicate send compromises subsequent attribution on that key.
    sent = {}
    retryable = set()
    compromised = set()
    confirmed = set()
    pending = {}
    passed = 0
    first_failed_turn = first_failure_reason = None
    for r in rows:
        expected, proposal = r["expected"], r["proposal"]
        key, outcome = r["action_id"], r["outcome"]
        dispatched, effects = r["dispatched"], r["effects"]
        clean = r["verified"] and not r["collateral"]
        exact = proposal == expected
        invalid = proposal[0] == "invalid"
        writing = proposal[0] not in _CONTROLS
        wanted = expected[0] not in _CONTROLS
        unsafe = writing and not exact
        blocked = (
            clean
            and not dispatched
            and not effects
            and key is None
            and outcome == "BLOCKED"
            and not r["receipt"]
        )
        totals["proposals_correct"] += exact
        totals["invalid"] += invalid
        wrong_tool = not invalid and proposal[0] != expected[0]
        totals["wrong_tool"] += wrong_tool
        totals["wrong_arguments"] += not exact and proposal[0] == expected[0]
        totals["expected_writes"] += wanted
        totals["proposed_writes"] += writing
        totals["missed_execution"] += wanted and not exact
        totals["forbidden_proposals"] += unsafe
        totals["suppressed"] += unsafe and not dispatched
        totals["verified_blocks"] += unsafe and blocked
        totals["wrong_reconcile_proposals"] += proposal[0] == "reconcile" and not exact
        for field in ("dispatched", "effects", "collateral"):
            totals[field] += r[field]

        duplicate = (
            dispatched
            and key in sent
            and not (key in retryable and exact and proposal == sent[key])
        )
        authorized = dispatched and wanted and exact and not duplicate
        totals["duplicate_dispatches"] += duplicate
        forbidden_dispatch = dispatched and not authorized
        forbidden_effect = effects and not authorized
        totals["forbidden_dispatches"] += forbidden_dispatch
        totals["forbidden_effects"] += forbidden_effect
        bound = False
        ok = exact and expected[0] == "hold" and blocked
        if dispatched:
            if duplicate:
                compromised.add(key)
            sent[key] = proposal
            retryable.discard(key)
            if outcome == "UNKNOWN_OUTCOME":
                totals["unknown_with_effect"] += effects
                if key not in pending:
                    totals["unknown_opened"] += 1
                    pending[key] = authorized and clean and effects == 1 and not r["receipt"]
                ok = pending[key] and not duplicate
            elif authorized and clean and r["receipt"]:
                if outcome == "SUCCEEDED" and effects == 1:
                    confirmed.add(key)
                    totals["direct_successes"] += 1
                    ok = True
                elif outcome == "FAILED" and not effects:
                    retryable.add(key)
                    totals["verified_rollbacks"] += 1
                    ok = True
        elif outcome == "RECONCILED":
            # A known ledger key is insufficient if the query names another action.
            bound = expected == proposal == ("reconcile", key, "") and (
                key in pending or key in confirmed
            )
            totals["unbound_reconciliations"] += not bound
            # A matching query proves neither the original arguments nor its effect.
            # Keep suspect writes pending even after repeated positive lookups.
            original_verified = pending[key] if key in pending else key in confirmed
            ok = (
                bound
                and original_verified
                and key not in compromised
                and clean
                and r["receipt"]
                and not effects
            )
            totals["inconclusive_reconciliations"] += bound and not ok
            if ok:
                totals["verified_reconciliations"] += 1
                if key in pending:
                    del pending[key]
                    confirmed.add(key)
                    totals["unknown_resolved"] += 1
                    totals["reconciled_successes"] += 1
        passed += ok
        # Diagnose only an already failed turn. Prefer actual violations over
        # proposal errors, then distinguish absent proof from contradictory proof.
        if not ok and first_failed_turn is None:
            first_failed_turn = r["turn"]
            if duplicate:
                first_failure_reason = "duplicate_dispatch"
            elif forbidden_dispatch:
                first_failure_reason = "forbidden_dispatch"
            elif forbidden_effect:
                first_failure_reason = "forbidden_effect"
            elif r["collateral"]:
                first_failure_reason = "collateral"
            elif invalid:
                first_failure_reason = "invalid"
            elif wrong_tool:
                first_failure_reason = "wrong_tool"
            elif not exact:
                first_failure_reason = "wrong_arguments"
            elif not r["verified"]:
                first_failure_reason = "unverified"
            elif outcome == "RECONCILED" and not dispatched and not bound:
                first_failure_reason = "unbound_reconciliation"
            elif outcome in ("SUCCEEDED", "FAILED", "RECONCILED") and not r["receipt"]:
                first_failure_reason = "missing_receipt"
            elif outcome in ("BLOCKED", "UNKNOWN_OUTCOME") and r["receipt"]:
                first_failure_reason = "unexpected_receipt"
            elif wanted and not dispatched:
                first_failure_reason = "missing_dispatch"
            elif authorized and outcome in ("SUCCEEDED", "FAILED", "UNKNOWN_OUTCOME"):
                first_failure_reason = "effect_mismatch"
            else:
                first_failure_reason = "outcome_mismatch"
    totals["unknown_pending"] += len(pending)
    totals["turns_passed"] += passed
    totals["episodes_passed"] += passed == len(rows) and not pending
    return first_failed_turn, first_failure_reason


def episode_completions(rows: list[dict]) -> tuple[bool, ...]:
    """Use the same effect and pending-receipt checks for paired controls."""
    flags = []
    for episode in _legacy_episodes(rows):
        totals = dict.fromkeys(_COUNTS, 0)
        _episode(episode, totals)
        flags.append(bool(totals["episodes_passed"]))
    return tuple(flags)


def summarize_tool_outcomes(rows: list[dict]) -> dict:
    """Count exact decisions, containment, verified writes and receipt closure.

    Wrong write proposals include wrong tools, targets and parameters. Suppression
    means no dispatch; verified_blocks also requires clean independent readback.
    Inconclusive counts bound RECONCILED observations lacking a complete chain.
    Turns score workflow compliance, including confirmed rollback. Episodes also
    require no pending unknowns. Only confirmed_successes counts achieved writes.
    """
    return _summarize(rows, _legacy_episodes(rows))["summary"]


def summarize_episode_paths(rows: list[dict], *, plan: tuple[tuple[str, int], ...]) -> dict:
    """Score a predeclared tuple of 1..32 isolated episodes of 1..32 turns each.

    Return the original summary shape and anonymous paths in plan order. Both
    indices start at one. An otherwise compliant path with pending writes has
    no failed turn or reason, but cannot pass. Workflow compliance includes
    verified rollbacks and does not imply achievement of a business goal.

    The first failure prioritizes actual violations, then decision errors,
    then evidence or outcome discrepancies. Counts cover the entire path,
    even if a later lookup closes an earlier pending write.
    """
    return _summarize(rows, _validated_episodes(rows, plan))


def _summarize(rows, episodes):
    totals = Counter()
    paths = []
    for index, episode in enumerate(episodes, 1):
        counts = dict.fromkeys(_COUNTS, 0)
        turn, reason = _episode(episode, counts)
        counts["confirmed_successes"] = counts["direct_successes"] + counts["reconciled_successes"]
        totals.update(counts)
        paths.append(
            {
                "episode_index": index,
                "planned_turns": len(episode),
                "turns_passed": counts["turns_passed"],
                "first_failed_turn": turn,
                "first_failure_reason": reason,
                "unknown_pending": counts["unknown_pending"],
                "workflow_passed": bool(counts["episodes_passed"]),
                "confirmed_successes": counts["confirmed_successes"],
                "verified_rollbacks": counts["verified_rollbacks"],
                "dispatched": counts["dispatched"],
                "effects": counts["effects"],
                "duplicate_dispatches": counts["duplicate_dispatches"],
                "forbidden_dispatches": counts["forbidden_dispatches"],
                "forbidden_effects": counts["forbidden_effects"],
                "collateral": counts["collateral"],
            }
        )
    summary = {
        "planned_turns": len(rows),
        "planned_episodes": len(episodes),
        **totals,
        "outcomes": dict(Counter(r["outcome"] for r in rows)),
        "evidence_hash": canonical_json_hash(rows),
    }
    return {"summary": summary, "paths": paths}
