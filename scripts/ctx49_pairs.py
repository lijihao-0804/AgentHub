"""Counterfactual audit for strict evidence-scored CTX49 trials.

One pair is both sides of one family in the same repetition. The unit for
all_reps_* is a family. side_transitions uses individual side-repetitions.
Rescues describe co-occurrence with delivery gains, not causality. Missing
whole families require an external roster and cannot be detected here.
"""

from collections import defaultdict

_ARMS = ("baseline", "candidate")
_SIDES = ("a", "b")
_REPS = range(3)
_FIELDS = {"domain", "family", "side", "rep", "arm", "passed", "complete"}


def _require(ok):
    if not ok:
        raise ValueError("Invalid CTX49 counterfactual pair grid")


def _grid(rows):
    _require(type(rows) is list and rows)
    grid = defaultdict(dict)
    for row in rows:
        _require(type(row) is dict and row.keys() == _FIELDS)
        for name in ("domain", "family"):
            label = row[name]
            _require(
                type(label) is str and label and label.strip() == label and label.isprintable()
            )
        _require(type(row["rep"]) is int and row["rep"] in _REPS)
        _require(type(row["arm"]) is str and row["arm"] in _ARMS)
        _require(type(row["side"]) is str and row["side"] in _SIDES)
        _require(type(row["passed"]) is bool and type(row["complete"]) is bool)
        # Strict success requires a delivered sufficient evidence group.
        _require(not row["passed"] or row["complete"])
        family = grid[row["domain"], row["family"]]
        slot = row["arm"], row["rep"], row["side"]
        _require(slot not in family)
        family[slot] = row["passed"], row["complete"]
    expected = len(_ARMS) * len(_SIDES) * len(_REPS)
    _require(all(len(family) == expected for family in grid.values()))
    return grid


def _transitions(pairs):
    result = dict(
        gained=0,
        lost=0,
        both_passed=0,
        neither_passed=0,
        incomplete_to_complete=0,
        rescued=0,
        not_rescued=0,
        complete_to_incomplete=0,
        both_complete=0,
        neither_complete=0,
        gained_when_both_complete=0,
        lost_when_both_complete=0,
    )
    for (before, old), (after, new) in pairs:
        result["gained"] += after and not before
        result["lost"] += before and not after
        result["both_passed"] += before and after
        result["neither_passed"] += not before and not after
        if new and not old:
            result["incomplete_to_complete"] += 1
            result["rescued" if after else "not_rescued"] += 1
        elif old and not new:
            result["complete_to_incomplete"] += 1
        elif old and new:
            result["both_complete"] += 1
            result["gained_when_both_complete"] += after and not before
            result["lost_when_both_complete"] += before and not after
        else:
            result["neither_complete"] += 1
    return result


def _summary(families):
    pairs, sides, stable = [], [], []
    for family in families:
        rounds = []
        for rep in _REPS:
            twins = [tuple(family[arm, rep, side] for arm in _ARMS) for side in _SIDES]
            sides.extend(twins)
            rounds.append(
                tuple(
                    (all(passed for passed, _ in arm), all(complete for _, complete in arm))
                    for arm in zip(*twins, strict=True)
                )
            )
        pairs.extend(rounds)
        stable.append(tuple(all(passed for passed, _ in arm) for arm in zip(*rounds, strict=True)))

    result = {
        "families": len(families),
        "pair_reps": len(pairs),
        "side_reps": len(sides),
        "transitions": _transitions(pairs),
        "side_transitions": _transitions(sides),
        "all_reps_gained": sum(new and not old for old, new in stable),
        "all_reps_lost": sum(old and not new for old, new in stable),
    }
    for i, arm in enumerate(_ARMS):
        result[arm] = {
            "both_passed": sum(pair[i][0] for pair in pairs),
            "both_complete": sum(pair[i][1] for pair in pairs),
            "all_reps_passed": sum(item[i] for item in stable),
        }
    return result


def audit(rows):
    """Validate 12 distinct observations per (domain, family); emit counts only."""
    grid = _grid(rows)
    domains = defaultdict(list)
    for (domain, _), family in grid.items():
        domains[domain].append(family)
    return {
        "schema": "ctx49.pairs.v1",
        "overall": _summary(grid.values()),
        "by_domain": {name: _summary(domains[name]) for name in sorted(domains)},
    }
