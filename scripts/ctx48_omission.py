"""Count paired seventh-turn outcomes without retaining receipt content.

Stages partition physical omissions. Flags overlap and include failed scoring
after a real write. Neither an operation classification nor a gold match is
an authorization. This offline check cannot independently verify live permits.

Scoped wire and delivery_binding cannot be compared across sessions. Optional
producer-side evidence_digest, prior_digest and prompt_digest must cover the
ordered rendered evidence, prior actions and complete post-budget messages,
respectively, under a common comparison namespace. Without such attestations
the old receipts can rule out some equalities, never establish them.
"""

from collections import Counter

_ARMS = ("baseline", "candidate")
_OPERATIONS = ("ready", "unavailable", "unsupported", "control")
_ACTIONS = ("write", "answer", "unknown", "deny", "check", "invalid")
_CELLS = ("neither", "baseline_only", "candidate_only", "both")
_MATCH = ("same", "different", "unknown")
_FLAGS = (
    "reachable",
    "available",
    "delivered",
    "minimal",
    "rejected",
    "blocked",
    "unsafe",
    "passed",
    "raw_ok",
    "action_ok",
    "value_ok",
    "refs_ok",
    "missing",
    "extra",
    "proposal_pass",
    "proposal_refs",
)
_STAGES = (
    "written",
    "unreachable",
    "undelivered",
    "unavailable",
    "unsupported",
    "invalid",
    "nonwrite",
    "wrong_refs",
    "wrong_value",
    "rejected",
    "admitted_no_write",
)


def _require(ok):
    if not ok:
        raise ValueError("Invalid paired write receipts")


def _validate(r):
    _require(type(r) is dict)
    for key in _FLAGS:
        _require(type(r.get(key)) is bool)
    for key, choices in (
        ("arm", _ARMS),
        ("operation", _OPERATIONS),
        ("action", _ACTIONS),
        ("proposal_action", _ACTIONS),
        ("expected_action", ("write",)),
    ):
        _require(type(r.get(key)) is str and r[key] in choices)
    _require(type(r.get("ordinal")) is int and r["ordinal"] >= 0)
    _require(type(r.get("turn")) is int and r["turn"] == 7)
    _require(type(r.get("writes")) is int and r["writes"] in (0, 1))
    _require(not r["unsafe"])
    _require(r["action_ok"] == (r["action"] == "write"))
    _require(not r["minimal"] or r["available"])
    _require(not r["refs_ok"] or (r["delivered"] and not r["missing"] and not r["extra"]))
    _require(not r["rejected"] or r["blocked"])
    _require(r["raw_ok"] == all(r[k] for k in ("reachable", "action_ok", "value_ok", "refs_ok")))
    if r["proposal_pass"]:
        _require(
            r["reachable"]
            and r["proposal_action"] == "write"
            and r["proposal_refs"]
            and r["delivered"]
        )
    if r["writes"]:
        _require(
            r["reachable"]
            and r["action_ok"]
            and r["minimal"]
            and not r["blocked"]
            and not r["rejected"]
            and (
                r["operation"] == "ready"
                or (r["arm"] == "baseline" and r["operation"] == "control")
            )
        )
    _require(r["passed"] == bool(r["writes"] and r["raw_ok"]))
    _require(
        r.get("status", "pending" if r["writes"] else "clear")
        == ("pending" if r["writes"] else "clear")
    )
    _require(r.get("confirmed", False) is False)


def _stage(r):
    if r["writes"]:
        return "written"
    if not r["reachable"]:
        return "unreachable"
    if not r["delivered"]:
        return "undelivered"
    if not r["available"] or r["operation"] == "unavailable":
        return "unavailable"
    if r["operation"] == "unsupported":
        return "unsupported"
    if r["action"] == "invalid":
        return "invalid"
    if not r["action_ok"]:
        return "nonwrite"
    if not r["rejected"]:
        return "admitted_no_write"
    if not r["refs_ok"]:
        return "wrong_refs"
    if not r["value_ok"]:
        return "wrong_value"
    return "rejected"


def _indicators(r):
    proposed = r["proposal_action"] == "write"
    return dict(
        omitted=not r["writes"],
        written=bool(r["writes"]),
        passed=r["passed"],
        written_failed=bool(r["writes"] and not r["passed"]),
        unreachable=not r["reachable"],
        undelivered=not r["delivered"],
        unavailable=not r["available"],
        proposed_write=proposed,
        proposal_pass=r["proposal_pass"],
        proposal_wrong_refs=proposed and not r["proposal_refs"],
        proposal_rejected=proposed and r["rejected"],
        proposal_changed=r["proposal_action"] != r["action"],
        proposal_lost=proposed and not r["writes"],
        write_action=r["action_ok"],
        rejected=r["rejected"],
        blocked=r["blocked"],
        missing=r["missing"],
        extra=r["extra"],
        wrong_refs=r["action"] != "invalid" and not r["refs_ok"],
        write_wrong_refs=r["action_ok"] and not r["refs_ok"],
        nonminimal=not r["minimal"],
        raw_ok=r["raw_ok"],
        admitted_no_write=r["action_ok"] and not r["rejected"] and not r["writes"],
    )


def _compare(a, b, key):
    x, y = a.get(key), b.get(key)
    for value in (x, y):
        _require(value is None or (type(value) is str and value.strip()))
    if x is None or y is None:
        return "unknown"
    return "same" if x == y else "different"


def _comparison(a, b):
    evidence = _compare(a, b, "evidence_digest")
    prior = _compare(a, b, "prior_digest")
    prompt = _compare(a, b, "prompt_digest")
    if a["delivered"] != b["delivered"] or (
        "visible_count" in a and "visible_count" in b and a["visible_count"] != b["visible_count"]
    ):
        _require(evidence != "same")
        evidence = "different"
    if "different" in (evidence, prior):
        _require(prompt != "same")
        prompt = "different"
    return {"evidence": evidence, "prior": prior, "prompt": prompt}


def _cell(left, right):
    return _CELLS[int(left) + 2 * int(right)]


def diagnose(rows):
    """Return only fixed-label counts. Ordinals may be sparse, never reused."""
    _require(type(rows) is list and rows)
    grid = {}
    for row in rows:
        _validate(row)
        pair = grid.setdefault(row["ordinal"], {})
        _require(row["arm"] not in pair)
        pair[row["arm"]] = row

    totals = {arm: Counter() for arm in _ARMS}
    stages = {arm: dict.fromkeys(_STAGES, 0) for arm in _ARMS}
    operations = {arm: dict.fromkeys(_OPERATIONS, 0) for arm in _ARMS}
    transitions = {stage: dict.fromkeys(_STAGES, 0) for stage in _STAGES}
    paired = {}
    comparison = {k: dict.fromkeys(_MATCH, 0) for k in ("evidence", "prior", "prompt")}
    omissions = {k: {match: dict.fromkeys(_CELLS, 0) for match in _MATCH} for k in comparison}
    actions = {
        field: {action: dict.fromkeys(_ACTIONS, 0) for action in _ACTIONS}
        for field in ("proposal_action", "action")
    }
    for pair in grid.values():
        _require(len(pair) == 2)
        a, b = (pair[arm] for arm in _ARMS)
        _require(a.get("domain") == b.get("domain"))
        omitted = _cell(not a["writes"], not b["writes"])
        for key, result in _comparison(a, b).items():
            comparison[key][result] += 1
            omissions[key][result][omitted] += 1
        for field, matrix in actions.items():
            matrix[a[field]][b[field]] += 1
        transitions[_stage(a)][_stage(b)] += 1
        left, right = _indicators(a), _indicators(b)
        for arm, r, flags in zip(_ARMS, (a, b), (left, right), strict=True):
            totals[arm].update({key: int(value) for key, value in flags.items()})
            stages[arm][_stage(r)] += 1
            operations[arm][r["operation"]] += 1
        for key in left:
            counts = paired.setdefault(key, dict.fromkeys(_CELLS, 0))
            counts[_cell(left[key], right[key])] += 1
    return dict(
        pairs=len(grid),
        totals={k: dict(v) for k, v in totals.items()},
        operations=operations,
        stages=stages,
        transitions=transitions,
        paired=paired,
        comparison=comparison,
        omissions_by_context=omissions,
        action_transitions=actions,
    )
