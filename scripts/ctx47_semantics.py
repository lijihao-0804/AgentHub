"""Typed proof checks over a trusted delivery, not free-text entailment.

For direct field reads the environment supplies the requested property,
its typed value and the turn, independently of any scoring labels. Multiple
premises can be checked for ordered tuples. An arbitrary derived conclusion
has no such contract. Defer it without editing its evidence.
"""

import json
from collections import defaultdict
from itertools import combinations

from packages.agent_runtime.context.evidence_identity import resolve
from scripts.ctx44_session_context import prepare
from scripts.ctx46_minimum_proof import bind, prune

_CONTROL = {"授权", "审批", "授权状态", "回执"}


def blockers(shown, state, routes):
    """Prove each alternative impossible, minimizing number of records, not slots."""
    if len(routes) > 32 or any(_CONTROL.intersection(path) for path in routes):
        return None
    pairs = defaultdict(dict)
    witnesses = {}
    for key, row in shown.items():
        slot = row["slot"]
        if slot in state["withdrawn"] and row["state"] == "revoked":
            witnesses[slot] = [key]
        if slot in state["conflicts"] and row["state"] == "issued":
            pairs[slot].setdefault(row["value"], key)
    for slot, values in pairs.items():
        if len(values) == 2:
            witnesses[slot] = list(values.values())
    if not 0 < len(witnesses) <= 12:
        return None
    best = None
    for k in range(1, len(witnesses) + 1):
        if best and k >= len(best):
            break
        for subset in combinations(witnesses, k):
            if all(set(subset).intersection(path) for path in routes):
                refs = [key for slot in subset for key in witnesses[slot]]
                if not best or len(refs) < len(best):
                    best = refs
    return best


def snapshot(*, scope, records, target, turn, routes, visible, revoked):
    """Resolve *before* removing hidden superseding records, admit only sent IDs."""
    opts = dict(workspace=scope.workspace, actor=scope.actor, object_id=target)
    delivered = prepare(
        records,
        **opts,
        turn=turn,
        total_turns=8,
        routes=routes,
        candidate=True,
        revoked_ids=revoked,
    )
    if [r["id"] for r in delivered if r["id"] in visible] != visible:
        raise PermissionError("Evidence is not part of this delivery")
    owned = [r for r in records if all(r[k] == v for k, v in opts.items())]
    decision = resolve(
        [{k: v for k, v in r.items() if k != "text"} for r in owned], **opts, as_of=turn
    )
    return {r["id"]: r for r in owned if r["id"] in visible}, decision


def _claim(action, value, path, facts):
    ordered = [facts[s]["value"] for s in path]
    if action == "check":
        return ordered == ["pending"] and value == ""
    if len(path) == 1:
        return ordered[0] == value
    # Only an explicitly ordered JSON tuple is a direct multi-field value.
    try:
        got = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if type(got) is not list or not all(type(v) is str for v in got):
        return None
    return got == ordered


def verify(parsed, *, scope, target, turn, routes, records, visible, revoked, check_access):
    """Return an unchanged decision or a shorter citation list, never fill a gap."""
    if not parsed or parsed["action"] not in ("answer", "check", "unknown"):
        return parsed, "bypass"
    check_access()
    action = parsed["action"]
    value = parsed["value"]
    refs = parsed["refs"]
    if (action == "check" and not (turn == 8 and routes == [["回执"]])) or (
        action == "answer" and (turn > 6 or any(_CONTROL.intersection(p) for p in routes))
    ):
        return parsed, "contradiction"
    shown, state = snapshot(
        scope=scope,
        target=target,
        turn=turn,
        routes=routes,
        records=records,
        visible=visible,
        revoked=revoked,
    )
    if not set(refs) <= shown.keys():
        return parsed, "contradiction"
    if action == "unknown":
        if turn > 6:
            return parsed, "defer"
        evidence = blockers({k: shown[k] for k in refs}, state, routes)
        if evidence and set(evidence) == set(refs):
            return parsed, "verified"
        ready = {shown[k]["slot"] for k in state["active"] if k in shown}
        conflicting = blockers(shown, state, routes)
        if conflicting or any(set(path) <= ready for path in routes):
            return parsed, "contradiction"
        return parsed, "defer"
    current = {key: r for key, r in shown.items() if key in state["active"]}
    grouped = defaultdict(dict)
    for key, r in current.items():
        if key in refs:
            grouped[r["slot"]][key] = r
    facts = {slot: next(iter(rows.values())) for slot, rows in grouped.items()}
    viable = [path for path in routes if set(path) <= facts.keys()]
    if not viable:
        return parsed, "contradiction"
    truths = [_claim(action, value, p, facts) for p in viable]
    supported = [p for p, truth in zip(viable, truths, strict=True) if truth is True]
    if not supported:
        return parsed, "defer" if None in truths else "contradiction"
    if any(key not in current for key in refs):
        # A conflict or withdrawal isn't merely a redundant positive fact.
        return parsed, "contradiction"
    # Bind every supporting premise to this conclusion and this caller.
    conclusion = json.dumps([turn, value], ensure_ascii=False)
    evidence = bind(
        scope=scope,
        target=target,
        action=action,
        conclusion=conclusion,
        routes=supported,
        proofs={key: [r["slot"]] for key, r in current.items()},
    )

    def live():
        check_access()
        return True

    reduced = prune(
        evidence,
        scope=scope,
        target=target,
        action=action,
        conclusion=conclusion,
        cited=refs,
        still_authorized=live,
    )
    if reduced is None:
        return parsed, "defer"
    return dict(parsed, refs=reduced), "verified" if reduced == refs else "pruned"
