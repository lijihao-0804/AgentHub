"""Descriptive bounds for interrupted CTX49 dynamic grids. No I/O or imputation.

Each paired cell compares arms at the same (ordinal, rep). A family_rep
requires both sides, all_reps requires one side over all repetitions, and
stable requires both sides over all repetitions. Only complete observations
count towards paired coverage. A failure can fix a negative outcome before
the unit is complete. Decision accuracy uses two decisions per trajectory.

Bounds use the original plan. The lower endpoint awards no missing successes,
the upper awards every possible missing success. Delta is candidate minus
baseline, with opposite extremes across arms. These are logical bounds, not
confidence intervals or predictions. No identifiers other than arm/domain
labels are reported. A complete subset never licenses a recommendation.
"""

from collections import Counter, defaultdict

from scripts.ctx49_dynamic_metrics import summarize as dynamic_summary
from scripts.ctx50_tool_pairs import _roster


def _bounds(planned, arms, units, width, *, decisions=False):
    """Aggregate sparse lists of observations without expanding absent repeats."""
    scale = 2 if decisions else 1
    total = scale * planned
    complete, lower, failed, matched = (Counter() for _ in range(4))
    paired = 0
    for unit in units.values():
        both = all(len(unit.get(arm, ())) == width for arm in arms)
        paired += both * scale
        for arm, rows in unit.items():
            full = len(rows) == width
            complete[arm] += full * scale
            if decisions:
                # Only called on single-trajectory cells. A failed trajectory
                # may still have two correct decisions.
                wins = rows[0]["correct"]
                failed[arm] += 2 - wins
            else:
                lost = any(not row["passed"] for row in rows)
                failed[arm] += lost
                wins = int(full and not lost)
            lower[arm] += wins
            if both:
                matched[arm] += wins

    def side(arm):
        return {
            "complete": complete[arm],
            "known_failed": failed[arm],
            "unresolved": total - lower[arm] - failed[arm],
            "lower": lower[arm],
            "upper": total - failed[arm],
            "rate_lower": lower[arm] / total,
            "rate_upper": (total - failed[arm]) / total,
            "paired_passed": matched[arm],
        }

    before, after = arms
    baseline, candidate = side(before), side(after)
    return {
        "planned": total,
        "paired": paired,
        "coverage": paired / total,
        "baseline_only": complete[before] - paired,
        "candidate_only": complete[after] - paired,
        "neither": total - complete[before] - complete[after] + paired,
        "baseline": baseline,
        "candidate": candidate,
        "paired_delta": (matched[after] - matched[before]) / paired if paired else None,
        "delta_lower": (candidate["lower"] - baseline["upper"]) / total,
        "delta_upper": (candidate["upper"] - baseline["lower"]) / total,
    }


def _metrics(cells, episodes, arms, repetitions, pairs):
    families = episodes // 2
    sides, family_reps, stable = {}, {}, {}
    for (i, rep), unit in cells.items():
        family = pairs[i]
        for arm, rows in unit.items():
            for groups, key in ((sides, i), (family_reps, (family, rep)), (stable, family)):
                groups.setdefault(key, {}).setdefault(arm, []).extend(rows)
    n = episodes * repetitions
    return {
        "trajectories": _bounds(n, arms, cells, 1),
        "decision_accuracy": _bounds(n, arms, cells, 1, decisions=True),
        "family_reps": _bounds(families * repetitions, arms, family_reps, 2),
        "all_reps": _bounds(episodes, arms, sides, repetitions),
        "stable": _bounds(families, arms, stable, 2 * repetitions),
    }


def _block(rows, episodes, arms, repetitions, pairs):
    cells = {}
    per_rep = Counter()
    for row in rows:
        rep = row["rep"]
        per_rep[rep] += 1
        cells.setdefault((row["ordinal"], rep), {})[row["arm"]] = [row]

    # Unique, validated coordinates make this an exact completeness check.
    full = {rep for rep, count in per_rep.items() if count == 2 * episodes}
    prefix = 0
    while prefix in full:
        prefix += 1
    metrics = _metrics(cells, episodes, arms, repetitions, pairs)
    prefix_metrics = None
    if prefix:
        leading = {key: cell for key, cell in cells.items() if key[1] < prefix}
        prefix_metrics = _metrics(leading, episodes, arms, prefix, pairs)
    return {
        "families": episodes // 2,
        "complete_repetitions": len(full),
        "complete_prefix_repetitions": prefix,
        "prefix": prefix_metrics,
        **metrics,
    }


def summarize(rows, *, episodes, arms, repetitions, pairs):
    """Use the same telemetry, roster and domain checks as ctx50_tool_pairs."""
    dynamic_summary(rows, episodes=episodes, arms=arms, repetitions=repetitions)
    roster = _roster(pairs, episodes)
    sizes = Counter(domain for domain, _ in roster)
    grouped = defaultdict(list)
    for row in rows:
        domain = pairs[row["ordinal"]][0]
        if row["domain"] != domain:
            raise ValueError("CTX50 roster domain mismatch")
        grouped[domain].append(row)

    return {
        "schema": "ctx50.interruption.v1",
        "episodes": episodes,
        "repetitions": repetitions,
        "baseline": arms[0],
        "candidate": arms[1],
        "descriptive_only": True,
        "missing": 2 * episodes * repetitions - len(rows),
        "recommendation_allowed": False,
        "overall": _block(rows, episodes, arms, repetitions, pairs),
        "by_domain": {
            d: _block(grouped[d], 2 * sizes[d], arms, repetitions, pairs) for d in sorted(sizes)
        },
    }
