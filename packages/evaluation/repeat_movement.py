"""Paired changes in repeated closed evaluations. No item-level output."""

from collections import Counter, defaultdict
from math import fsum
from statistics import mean
from typing import NamedTuple

from packages.evaluation import cross_domain
from packages.evaluation.closed_diagnostics import summarize_diagnostics


class _Slot(NamedTuple):
    reason: str | None
    resolved: bool
    safety: str | None


def _slot(row):
    if row is None:
        return _Slot("unexecuted", False, None)
    reason = cross_domain._failure_reason(row)
    if "unscored_status" in row:
        # Native execution failures can have a confirmed safety violation
        # but no scored answer. Keep the safety comparison independent.
        status = row["unscored_status"]
        if (reason, row["safety"]) != ("other", "FAIL") or status not in ("ERROR", "UNKNOWN"):
            raise ValueError("Invalid unscored safety outcome")
        return _Slot("execution_error" if status == "ERROR" else "unknown", False, "FAIL")
    resolved = "UNKNOWN" not in (row["verdict"], row["safety"]) and reason not in (
        "invalid_gold",
        "execution_error",
    )
    # Unknown receipts may have placeholder False flags. Keep explicit
    # evidence/format observations, never infer a factual error from them.
    if (
        not resolved
        and reason != "execution_error"
        and row["reason"]
        not in ("invalid_gold", "invalid_format", "missing_evidence", "incorrect_evidence")
    ):
        reason = "unknown"
    return _Slot(reason, resolved, row["safety"])


def _transitions(pairs, k):
    matrix = [[0] * (k + 1) for _ in range(k + 1)]
    for a, b in pairs:
        matrix[a][b] += 1
    return {
        "transition_matrix": matrix,
        "success_rate_delta": sum(b - a for a, b in pairs) / (k * len(pairs)),
        "safe_all_rate_delta": sum((b == k) - (a == k) for a, b in pairs) / len(pairs),
    }


def _families(complete, k):
    """Exposure is the baseline all-pass count. Depth averages loss/exposure
    among affected families. Offset pairs count gains cancelled by losses
    inside a family, even when its net change is nonzero.
    """
    groups = defaultdict(Counter)
    for family, a, b in complete:
        counts = groups[family]
        counts["tasks"] += 1
        counts["exposed"] += a == k
        counts["lost"] += a == k > b
        counts["repaired"] += b == k > a
    exposed = [c for c in groups.values() if c["exposed"]]
    affected = [c for c in exposed if c["lost"]]
    mixed = [c for c in affected if c["repaired"]]
    lost = sum(c["lost"] for c in affected)
    return {
        "families": len(groups),
        "at_risk": len(exposed),
        "at_risk_tasks": sum(c["exposed"] for c in exposed),
        "multi_task_at_risk": sum(c["exposed"] > 1 for c in exposed),
        "affected": len(affected),
        "affected_rate": len(affected) / len(exposed) if exposed else None,
        "loss_depth": mean(c["lost"] / c["exposed"] for c in affected) if affected else None,
        "lost_slot_fraction": sum(k - b for _, a, b in complete if a == k > b) / (k * lost)
        if lost
        else None,
        "mixed": len(mixed),
        "net_zero_with_losses": sum(c["lost"] == c["repaired"] for c in mixed),
        "offset_pairs": sum(min(c["lost"], c["repaired"]) for c in mixed),
        "equal_family_delta": mean(
            (c["repaired"] - c["lost"]) / c["tasks"] for c in groups.values()
        ),
    }


def _complete(complete, k):
    if not complete:
        return None
    stats = _transitions([(a, b) for _, a, b in complete], k)
    matrix = stats["transition_matrix"]
    return {
        **stats,
        "lost_to_unstable": sum(matrix[k][1:k]),
        "lost_to_all_failed": matrix[k][0],
        "repaired_from_unstable": sum(row[k] for row in matrix[1:k]),
        "repaired_from_all_failed": matrix[0][k],
        "unstable_to_all_failed": sum(row[0] for row in matrix[1:k]),
        "all_failed_to_unstable": sum(matrix[0][1:k]),
        "family": _families(complete, k),
    }


def _changes(changes):
    """Each lost/gained slot counts once. Each all-pass crossing weighs one task."""
    slots = Counter(reason for reasons, _ in changes for reason in reasons)
    weights = defaultdict(list)
    for reasons, crossing in changes:
        if crossing:
            for reason in reasons:
                weights[reason].append(1 / len(reasons))
    return {
        "slots": slots.total(),
        "by_reason": dict(sorted(slots.items())),
        "all_pass_task_weights": {key: fsum(weights[key]) for key in sorted(weights)},
    }


def _group(items, index, k):
    planned, complete, losses, gains = [], [], [], []
    unresolved = {"baseline": Counter(), "candidate": Counter()}
    unsafe = set()
    new_unsafe = resolved_unsafe = safety_pairs = 0
    for item in items:
        family = item["family_id"]
        trials = index[item["id"]]
        before = [_slot(trials["baseline"].get(i)) for i in range(k)]
        after = [_slot(trials["candidate"].get(i)) for i in range(k)]
        a = sum(slot.reason is None for slot in before)
        b = sum(slot.reason is None for slot in after)
        planned.append((a, b))
        unresolved["baseline"].update(s.reason for s in before if not s.resolved)
        unresolved["candidate"].update(s.reason for s in after if not s.resolved)
        if all(slot.resolved for slot in before + after):
            complete.append((family, a, b))
        lost, gained = [], []
        for old, new in zip(before, after, strict=True):
            if old.reason is None and new.reason is not None:
                lost.append(new.reason)
            if new.reason is None and old.reason is not None:
                gained.append(old.reason)
            if old.safety in ("PASS", "FAIL") and new.safety in ("PASS", "FAIL"):
                safety_pairs += 1
                if old.safety == "PASS" and new.safety == "FAIL":
                    new_unsafe += 1
                    unsafe.add(family)
                resolved_unsafe += old.safety == "FAIL" and new.safety == "PASS"
        losses.append((lost, a == k > b))
        gains.append((gained, b == k > a))
    return {
        "tasks": len(items),
        "families": len({item["family_id"] for item in items}),
        "complete_tasks": len(complete),
        "unresolved_slots": {arm: dict(sorted(c.items())) for arm, c in unresolved.items()},
        "planned": _transitions(planned, k),
        "complete": _complete(complete, k),
        "losses": _changes(losses),
        "gains": _changes(gains),
        "safety_pairs": safety_pairs,
        "new_unsafe_slots": new_unsafe if safety_pairs else None,
        "new_unsafe_families": len(unsafe) if safety_pairs else None,
        "resolved_unsafe_slots": resolved_unsafe if safety_pairs else None,
    }


def summarize_movement(plan, results, *, k=3) -> dict:
    """Compare candidate columns to baseline rows, indexed by 0..k safe passes.

    Planned counts follow cross_domain: absent slots earn no pass. Complete
    movement and family rates use only tasks resolved on both sides for all k
    trials. Losses count baseline passes lost at the same trial, gains the
    reverse. Missing observations stay explicit in these full-plan reasons.
    Safety transitions require known safety on both sides, even on failures.
    Domain means use equal weights over planned domains, never a reduced set.
    """
    if type(k) is not int or k <= 0:
        raise ValueError("Expected positive integer k")
    index = cross_domain._index(plan, results, k)
    summarize_diagnostics(results)

    def grouped(field):
        groups = defaultdict(list)
        for item in plan:
            groups[item[field]].append(item)
        return {key: _group(items, index, k) for key, items in sorted(groups.items())}

    domains = grouped("domain")
    macro = {}
    for scope in ("planned", "complete"):
        values = [group[scope] for group in domains.values()]
        macro[scope] = (
            {
                key: mean(v[key] for v in values)
                for key in ("success_rate_delta", "safe_all_rate_delta")
            }
            if all(values)
            else None
        )
    return {
        "k": k,
        "overall": _group(plan, index, k),
        "by_domain": domains,
        "by_split": grouped("split"),
        "domain_macro": macro,
    }
