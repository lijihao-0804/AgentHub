"""Anonymous three-wave diagnostics. No release or model-selection decision.

Trials are logical waves, not arrival times. Within a domain the leading arm
can alternate by task and wave. Holding pass counts fixed and permuting one
arm's waves is an alignment check only: neither tasks nor waves need be
exchangeable, and cache, load and order effects cannot be separated here.
"""

from collections import defaultdict
from itertools import product

from packages.evaluation.repeat_movement import _slot, summarize_movement


def _three(k):
    if type(k) is not int or k != 3:
        raise ValueError("Switch diagnostics require exactly three trials")


def _count(x):
    return type(x) is int and x >= 0


def from_complete_counts(
    transition_matrix, gain_slots: int, loss_slots: int, *, complete_tasks: int | None = None, k=3
) -> dict:
    """Reconstruct W and bound adjacent reversals from matched complete counts.

    Rows are baseline pass counts, columns candidate. Supply gains and losses
    from exactly those tasks. Movement's full-plan slot totals are suitable
    only at full coverage. Arithmetic cannot establish input provenance.
    """
    _three(k)
    m = transition_matrix
    if (
        not isinstance(m, (list, tuple))
        or len(m) != 4
        or any(not isinstance(row, (list, tuple)) or len(row) != 4 for row in m)
        or not all(_count(n) for row in m for n in row)
        or not _count(gain_slots)
        or not _count(loss_slots)
    ):
        raise ValueError("Expected a 4x4 matrix and nonnegative integer slot counts")
    tasks = sum(map(sum, m))
    if complete_tasks is not None and (not _count(complete_tasks) or complete_tasks != tasks):
        raise ValueError("Task count does not match the transition matrix")

    # Each item needs at least |b-a| changes in its net direction. With three
    # trials, only the central four cells can add one gain AND one loss.
    gains = losses = 0
    for a, row in enumerate(m):
        for b, n in enumerate(row):
            gains += n * max(0, b - a)
            losses += n * max(0, a - b)
    diagonal = m[1][1] + m[2][2]
    eligible = diagonal + m[1][2] + m[2][1]
    both = gain_slots - gains
    if both != loss_slots - losses or not 0 <= both <= eligible:
        raise ValueError("Slot counts contradict the transition matrix")
    return {
        "tasks": tasks,
        "gain_slots": gain_slots,
        "loss_slots": loss_slots,
        "eligible_tasks": eligible,
        "bidirectional_tasks": both,
        "bidirectional_rate": both / tasks if tasks else None,
        "bidirectional_rate_among_eligible": both / eligible if eligible else None,
        # A mixed off-diagonal trajectory has no tie to separate its signs.
        "adjacent_reversal_bounds": [max(0, both - diagonal), both],
        "permuted_bidirectional_mean": (eligible + diagonal) / 3,
    }


def _directions(slots, task_id):
    def outcomes(arm, trial):
        slot = slots.get((task_id, arm, trial))
        if slot is None or not slot.resolved:
            return (0, 1)
        return (int(slot.reason is None),)

    return [
        {b - a for a in outcomes("baseline", r) for b in outcomes("candidate", r)} for r in range(3)
    ]


def _group(movement, items):
    gains = losses = both = adjacent = twice = 0
    both_bounds, adjacent_bounds = [0, 0], [0, 0]
    for directions in items:
        # At most 27 completions, preserving every known slot and its wave.
        possibilities = list(product(*directions))
        mixed = [1 in d and -1 in d for d in possibilities]
        reversals = [(x * y < 0) + (y * z < 0) for x, y, z in possibilities]
        for bounds, flags in ((both_bounds, mixed), (adjacent_bounds, reversals)):
            bounds[0] += all(flags)
            bounds[1] += any(flags)
        if len(possibilities) == 1:
            gains += possibilities[0].count(1)
            losses += possibilities[0].count(-1)
            both += mixed[0]
            adjacent += reversals[0] > 0
            twice += reversals[0] == 2

    # Use the legacy planned convention ONLY to bound what the old report
    # disclosed about its complete subset. It is not an imputed model score.
    planned = from_complete_counts(
        movement["planned"]["transition_matrix"],
        movement["gains"]["slots"],
        movement["losses"]["slots"],
        complete_tasks=movement["tasks"],
    )
    n = movement["complete_tasks"]
    complete = None
    eligible = 0
    if n:
        complete = from_complete_counts(
            movement["complete"]["transition_matrix"], gains, losses, complete_tasks=n
        )
        eligible = complete["eligible_tasks"]
        low, high = complete["adjacent_reversal_bounds"]
        if both != complete["bidirectional_tasks"] or not low <= adjacent <= high:
            raise ValueError("Wave order contradicts complete counts")
        complete.update(adjacent_reversal_tasks=adjacent, double_reversal_tasks=twice)
    wp = planned["bidirectional_tasks"]
    uncertain = planned["eligible_tasks"] - eligible
    lower, upper = max(0, wp - uncertain), min(wp, eligible)
    if not lower <= both <= upper:
        raise ValueError("Complete switches contradict planned counts")
    return {
        "tasks": movement["tasks"],
        "complete_tasks": n,
        "coverage": n / movement["tasks"],
        "complete": complete,
        "complete_bidirectional_bounds_from_movement": [lower, upper],
        "all_task_bounds": {
            "bidirectional_tasks": both_bounds,
            "adjacent_reversal_tasks": adjacent_bounds,
        },
    }


def summarize_switches(plan, results, *, k=3) -> dict:
    """Count both signs and adjacent opposite signs on fully resolved tasks.

    A tie never bridges a reversal. Bounds are inclusive task counts: one
    interval limits complete W given only movement aggregates; all_task_bounds
    instead allow every unresolved pass bit to vary independently. Neither is
    a confidence interval. The permutation mean averages the six candidate
    wave orders conditional on each task's two pass totals.
    """
    _three(k)
    movement = summarize_movement(plan, results, k=k)
    slots = {(r["id"], r["arm"], r["trial"]): _slot(r) for r in results}
    overall = []
    domains, splits = defaultdict(list), defaultdict(list)
    for task in plan:
        directions = _directions(slots, task["id"])
        overall.append(directions)
        domains[task["domain"]].append(directions)
        splits[task["split"]].append(directions)

    def groups(key, partition):
        return {name: _group(group, partition[name]) for name, group in movement[key].items()}

    return {
        "k": k,
        "order_note": (
            "Reversals follow logical trials. Within-domain arm order can vary by task "
            "and wave. Permuting candidate waves at fixed pass totals describes alignment "
            "only. It cannot establish arrival order, exchangeability or a causal effect."
        ),
        "overall": _group(movement["overall"], overall),
        "by_domain": groups("by_domain", domains),
        "by_split": groups("by_split", splits),
    }
