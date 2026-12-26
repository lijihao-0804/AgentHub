"""Check ordered literal reads against the existing delivered-evidence verifier."""

import json

from scripts.ctx48_composition import supports_record

from scripts import ctx47_semantics


def _array(value):
    """A first literal may itself start with brackets, e.g. a channel range."""
    if not value.lstrip().startswith("["):
        return False
    try:
        return type(json.loads(value)) is list
    except (ValueError, RecursionError):
        return False


def verify(parsed, **context):
    return _verify(parsed, supports=supports_record, **context)


def _verify(
    parsed,
    *,
    scope,
    target,
    turn,
    routes,
    records,
    visible,
    revoked,
    check_access,
    contract,
    supports,
):
    """Use a temporary JSON tuple only for authenticated multi-field reads.

    No trimming, unit conversion or text inference. A literal containing an
    internal separator cannot match a split component. The original proposal
    remains the public decision even when its proof can be shortened.
    """
    args = dict(
        scope=scope,
        target=target,
        turn=turn,
        routes=routes,
        records=records,
        visible=visible,
        revoked=revoked,
        check_access=check_access,
    )
    if (
        type(contract) is not str
        or contract != "ordered-literals-v1"
        or not parsed
        or parsed["action"] != "answer"
        or not routes
        or any(len(path) < 2 for path in routes)
    ):
        return ctx47_semantics.verify(parsed, **args)

    value = parsed["value"]
    if any(len(path) > 4 for path in routes) or type(value) is not str:
        check_access()
        return parsed, "contradiction"

    # Preserve the previous explicitly typed array format, including quoted
    # separators. The legacy verifier checks each member and its order.
    if _array(value):
        probe = parsed
    else:
        parts = value.split("、", 4)
        if not 2 <= len(parts) <= 4 or not all(parts):
            check_access()
            return parsed, "contradiction"
        probe = dict(parsed, value=json.dumps(parts, ensure_ascii=False))

    checked, verdict = ctx47_semantics.verify(probe, **args)
    if verdict in ("verified", "pruned"):
        # Bind the final (possibly reduced) citations to the delivered text
        # too. A rejected local read must not be accepted via model fallback.
        shown, _ = ctx47_semantics.snapshot(
            scope=scope,
            records=records,
            target=target,
            turn=turn,
            routes=routes,
            visible=visible,
            revoked=revoked,
        )
        check_access()
        if not all(key in shown and supports(shown[key]) for key in checked["refs"]):
            return parsed, "contradiction"
    if verdict == "pruned":
        return dict(parsed, refs=checked["refs"]), verdict
    if verdict == "defer":
        # An unverified tuple must not proceed as an accepted direct read.
        return parsed, "contradiction"
    return parsed, verdict
