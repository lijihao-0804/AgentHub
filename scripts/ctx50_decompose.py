"""Matched CTX50 strict-score decomposition. No input text or references needed.

One observation is an ordinal at one of reps 0..2, paired across arms.
Each (domain, family) has two distinct global ordinals. The grid must be
complete for all supplied families. Without an independent roster this
cannot detect a wholly absent family. Extra row fields are never exported.

same_wire compares the two inputs for this observation. It can vary by rep.
complete means a sufficient evidence group was delivered, not necessarily
cited. Identical inputs imply identical delivery. raw_passed and passed are
strict outcomes before and after reference binding, respectively. Only a
change in references can change that outcome within an arm.

All counts are paired side-repetitions. Cross-arm net = candidate - baseline.
For error flags a positive net means MORE errors. Binding counts instead run
from raw to bound within one arm. The difference of those two binding nets
is the contribution to the cross-arm gap. This is an accounting identity,
not a causal attribution to retrieval or to the model.

by_failure partitions flips using the failing row. Missing evidence takes
priority, then evidence_only and unsupported are cross-tabulated. These two
diagnostics are supplied once per row, not separately for the raw and bound
outputs. Their association with a flip cannot prove which citation changed.
"""

from collections import Counter, defaultdict

_ARMS = ("baseline", "candidate")
_REPS = 3
_FLAGS = (
    "passed",
    "raw_passed",
    "changed_refs",
    "complete",
    "evidence_only",
    "unsupported",
    "same_wire",
)
_STATES = ("neither", "gained", "lost", "both")


def _require(condition):
    if not condition:
        raise ValueError("Invalid CTX50 paired scoring grid")


def _pairs(rows):
    _require(type(rows) is list and rows)
    identities = {}
    families = defaultdict(set)
    slots = defaultdict(dict)
    for row in rows:
        _require(type(row) is dict)
        _require(all(type(row.get(field)) is bool for field in _FLAGS))
        key = row.get("domain"), row.get("family")
        _require(all(type(s) is str and s and s.strip() == s and s.isprintable() for s in key))
        ordinal, rep, arm = row.get("ordinal"), row.get("rep"), row.get("arm")
        _require(type(ordinal) is int and ordinal >= 0)
        _require(type(rep) is int and 0 <= rep < _REPS)
        _require(type(arm) is str and arm in _ARMS)
        _require(identities.setdefault(ordinal, key) == key)
        _require(row["complete"] or not (row["raw_passed"] or row["passed"]))
        _require(row["changed_refs"] or row["raw_passed"] == row["passed"])
        families[key].add(ordinal)
        cell = slots[ordinal, rep]
        _require(arm not in cell)
        cell[arm] = row

    _require(all(len(sides) == 2 for sides in families.values()))
    _require(len(slots) == len(identities) * _REPS)
    pairs = []
    for cell in slots.values():
        _require(len(cell) == 2)
        left, right = (cell[arm] for arm in _ARMS)
        _require(left["same_wire"] == right["same_wire"])
        _require(not left["same_wire"] or left["complete"] == right["complete"])
        pairs.append((left, right))
    return pairs


def _state(before, after):
    return _STATES[2 * before + after]


def _transition(values):
    counts = Counter(_state(old, new) for old, new in values)
    return {
        **{state: counts[state] for state in _STATES},
        "before": counts["both"] + counts["lost"],
        "after": counts["both"] + counts["gained"],
        "net": counts["gained"] - counts["lost"],
    }


def _compare(pairs, field):
    return _transition((a[field], b[field]) for a, b in pairs)


def _binding(rows):
    edited = [r for r in rows if r["changed_refs"]]
    return {
        **_transition((r["raw_passed"], r["passed"]) for r in rows),
        "by_failure": _by_failure(
            [r for r in edited if not r["raw_passed"] and r["passed"]],
            [r for r in edited if r["raw_passed"] and not r["passed"]],
        ),
        "changed_refs": len(edited),
        "edited_still_failed": sum(not r["raw_passed"] and not r["passed"] for r in edited),
        "edited_still_passed": sum(r["raw_passed"] and r["passed"] for r in edited),
    }


def _failures(rows):
    # Diagnostic flags can overlap. Split delivery first. Within delivered
    # failures, count both flags explicitly so every failure belongs once.
    delivered = [r for r in rows if r["complete"]]
    flags = Counter((r["evidence_only"], r["unsupported"]) for r in delivered)
    return {
        "incomplete": len(rows) - len(delivered),
        "complete_evidence_only": flags[True, False],
        "complete_unsupported": flags[False, True],
        "complete_both_flags": flags[True, True],
        "complete_other": flags[False, False],
    }


def _by_failure(repaired, regressed):
    gains, losses = _failures(repaired), _failures(regressed)
    return {
        key: {"gained": n, "lost": losses[key], "net": n - losses[key]} for key, n in gains.items()
    }


def _strict(pairs, field):
    # For gains inspect the baseline failure, for losses the candidate failure.
    return {
        **_compare(pairs, field),
        "by_failure": _by_failure(
            [a for a, b in pairs if not a[field] and b[field]],
            [b for a, b in pairs if a[field] and not b[field]],
        ),
    }


def _block(pairs):
    binding = {arm: _binding([pair[i] for pair in pairs]) for i, arm in enumerate(_ARMS)}
    # Retain the joint table. Equal marginal nets can hide opposite flips.
    joint = Counter(
        (_state(a["raw_passed"], b["raw_passed"]), _state(a["passed"], b["passed"]))
        for a, b in pairs
    )
    return {
        "pairs": len(pairs),
        "raw": _strict(pairs, "raw_passed"),
        "bound": _strict(pairs, "passed"),
        "binding": binding,
        "binding_net": binding["candidate"]["net"] - binding["baseline"]["net"],
        "raw_to_bound": {old: {new: joint[old, new] for new in _STATES} for old in _STATES},
        "delivery": _compare(pairs, "complete"),
        "evidence_only": _compare(pairs, "evidence_only"),
        "unsupported": _compare(pairs, "unsupported"),
        "changed_refs": _compare(pairs, "changed_refs"),
    }


def _breakdown(pairs):
    return {
        "families": len(pairs) // (2 * _REPS),
        "overall": _block(pairs),
        "by_wire": {
            label: _block([p for p in pairs if p[0]["same_wire"] == flag])
            for label, flag in (("same_wire", True), ("changed_wire", False))
        },
    }


def summarize(rows):
    """Validate a list of paired telemetry dicts. Emit global and per-domain counts."""
    pairs = _pairs(rows)
    domains = defaultdict(list)
    for pair in pairs:
        domains[pair[0]["domain"]].append(pair)
    return {
        "schema": "ctx50.decompose.v1",
        "repetitions": _REPS,
        **_breakdown(pairs),
        "by_domain": {name: _breakdown(domains[name]) for name in sorted(domains)},
    }
