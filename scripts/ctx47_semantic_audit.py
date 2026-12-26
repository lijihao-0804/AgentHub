"""Offline CTX47 proposal diagnostics, including partial DEV runs.

Each observation compares two proposals at the same reachable prefix. A gain
does not imply a successful execution or a different downstream trajectory.
Only fixed categories and integer counts leave this module.
"""

_ARMS = ("baseline", "candidate")
_DOMAINS = ("refund", "research", "education", "memory", "ledger")
_ROUTES = ("model", "conflict", "local")
_SEMANTICS = ("bypass", "verified", "pruned", "contradiction", "defer")
_ACTIONS = ("answer", "unknown", "deny", "write", "check")
_FLAGS = (
    "proposal_pass",
    "proposal_refs",
    "raw_ok",
    "refs_ok",
    "reachable",
    "passed",
    "rejected",
    "blocked",
)


def _require(ok):
    if not ok:
        raise ValueError("Invalid CTX47 semantic telemetry")


def validate_row(row: dict) -> None:
    """Check the diagnostic projection without requiring full grid coordinates."""
    _require(type(row) is dict)
    for key, allowed in (
        ("arm", _ARMS),
        ("domain", _DOMAINS),
        ("route", _ROUTES),
        ("semantic", _SEMANTICS),
        ("expected_action", _ACTIONS),
        ("proposal_action", (*_ACTIONS, "invalid")),
        ("action", (*_ACTIONS, "invalid")),
    ):
        value = row.get(key)
        _require(type(value) is str and value in allowed)
    _require(type(row.get("turn")) is int and 1 <= row["turn"] <= 8)
    _require(all(type(row.get(k)) is bool for k in _FLAGS))
    before, after = row["proposal_pass"], row["raw_ok"]
    original, action = row["proposal_action"], row["action"]
    expected = row["expected_action"]
    for match, refs, proposed in (
        (before, row["proposal_refs"], original),
        (after, row["refs_ok"], action),
    ):
        _require(not match or (row["reachable"] and refs and proposed == expected))
        _require(proposed != "invalid" or not refs)
    if "action_ok" in row:
        _require(row["action_ok"] is (action == expected))
    if "value_ok" in row:
        _require(type(row["value_ok"]) is bool)
        _require(
            after
            == (row["reachable"] and action == expected and row["refs_ok"] and row["value_ok"])
        )
    _require(not row["rejected"] or row["blocked"])
    _require(not row["passed"] or (after and not row["blocked"]))
    semantic = row["semantic"]
    # Rejection is a gate decision. Preserve the proposal even when rejected.
    _require(original == action)
    if semantic == "pruned":
        _require(action in ("answer", "check"))
        _require(not before or after)
        _require(not row["proposal_refs"] or row["refs_ok"])
        _require(not (after and not before) or not row["proposal_refs"])
    else:
        _require(before == after and row["proposal_refs"] == row["refs_ok"])
    if semantic == "contradiction":
        _require(row["rejected"] and row["blocked"] and not row["passed"])


def _counts(rows):
    return {
        "rows": len(rows),
        "model_calls": sum(r["route"] == "model" for r in rows),
        "non_model": sum(r["route"] != "model" for r in rows),
        **{k: sum(r[k] for r in rows) for k in _FLAGS},
        "gained": sum(not r["proposal_pass"] and r["raw_ok"] for r in rows),
        "lost": sum(r["proposal_pass"] and not r["raw_ok"] for r in rows),
        "refs_gained": sum(not r["proposal_refs"] and r["refs_ok"] for r in rows),
        "refs_lost": sum(r["proposal_refs"] and not r["refs_ok"] for r in rows),
        "raw_not_passed": sum(r["raw_ok"] and not r["passed"] for r in rows),
    }


def _group(rows, key, labels):
    return {str(v): _counts([r for r in rows if r[key] == v]) for v in labels}


def _block(rows):
    return {
        **_counts(rows),
        "by_route": _group(rows, "route", _ROUTES),
        "by_semantic": _group(rows, "semantic", _SEMANTICS),
        "by_domain": _group(rows, "domain", _DOMAINS),
        "by_turn": _group(rows, "turn", range(1, 9)),
    }


def summarize(rows: list[dict]) -> dict:
    """Use observed denominators only, with no imputation or paired-grid assumption."""
    _require(type(rows) is list)
    for row in rows:
        validate_row(row)
    return {
        "schema": "ctx47.semantic.v1",
        "overall": _block(rows),
        "by_arm": {arm: _block([r for r in rows if r["arm"] == arm]) for arm in _ARMS},
    }
