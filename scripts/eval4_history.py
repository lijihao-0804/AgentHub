"""How much of a multi-turn problem actually requires earlier turns?

For a fixed replay, a policy that sees only the given bytes has at most one
mode per group. Even independent randomization cannot improve its expected
accuracy on that group. These are input-ambiguity diagnostics on the supplied
prefixes, not claims about an agent's memory or the reachability of new paths.
Only aggregate counts leave audit(). Accept trusted synthetic wire data only.
"""

import json
from collections import Counter, defaultdict

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.tool_outcomes import _action
from scripts.eval4_action_dialog import _OUTCOMES, _request, _unique

_WINDOWS = (0, 1, 2, 3)


def _wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def view_keys(system, user, windows=_WINDOWS):
    """Digest wire-exact views. Preserve byte order and types. Never expose keys publicly."""
    if type(system) is not str or not system.strip() or type(user) is not str:
        raise ValueError("Expected ActionDialog wire strings")
    if len(system.encode()) + len(user.encode()) > 6000:
        raise ValueError("Outside ActionDialog input budget")
    try:
        body = json.loads(user, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("Invalid ActionDialog wire") from exc
    if (
        type(body) is not dict
        or set(body) != {"previous", "policy", "request", "facts", "tools"}
        or type(body["previous"]) is not list
        or len(body["previous"]) > 4
        or _wire(body) != user
    ):
        raise ValueError("Expected a compact five-turn ActionDialog payload")
    _request(body["policy"], body["request"], body["facts"], body["tools"])
    history = body["previous"]
    for turn in history:
        if (
            type(turn) is not dict
            or set(turn) != {"request", "proposal", "outcome"}
            or type(turn["request"]) is not str
            or not turn["request"].strip()
            or type(turn["proposal"]) is not list
            or not _action(tuple(turn["proposal"]), proposal=True)
            or type(turn["outcome"]) is not str
            or turn["outcome"] not in _OUTCOMES
        ):
            raise ValueError("Invalid visible history")
    keys = {"full": canonical_json_hash([system, user])}
    for k in windows:
        if type(k) is not int or k < 0:
            raise ValueError("Expected nonnegative integer history windows")
        name = f"last_{k}" if k else "current"
        if name in keys:
            raise ValueError("Duplicate window")
        body["previous"] = history[-k:] if k else []
        keys[name] = canonical_json_hash([system, _wire(body)])
    return keys


def count_views(observations):
    groups = defaultdict(lambda: defaultdict(Counter))
    n = 0
    for views, expected in observations:
        if type(expected) is list:
            expected = tuple(expected)
        if not _action(expected, proposal=False):
            raise ValueError("Missing or invalid required action")
        if "full" not in views or (n and groups.keys() != views.keys()):
            raise ValueError("Incomplete history window coverage")
        n += 1
        label = canonical_json_hash(expected)
        for window, key in views.items():
            groups[window][key][label] += 1
    if not n:
        raise ValueError("Empty observation pool")
    report = {"turns": n}
    for name, buckets in groups.items():
        conflicts = [c for c in buckets.values() if len(c) > 1]
        report[name] = {
            "distinct_views": len(buckets),
            "repeated_views": sum(c.total() > 1 for c in buckets.values()),
            "conflicts": len(conflicts),
            "affected_turns": sum(c.total() for c in conflicts),
            "min_errors": sum(c.total() - max(c.values()) for c in conflicts),
        }
    for name in groups:
        report[name]["extra_min_errors"] = report[name]["min_errors"] - report["full"]["min_errors"]
    return report


def audit(observations, windows=_WINDOWS):
    """Measure conflicts in (system, user JSON, required action) triples.

    Zero extra misses only means the replay pool supplied no witness.
    """
    windows = tuple(windows)
    if not windows:
        raise ValueError("Select at least one history window")
    return count_views((view_keys(s, u, windows), a) for s, u, a in observations)
