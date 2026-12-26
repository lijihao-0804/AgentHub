"""Offline 2x2 history selection × prompt comparison on matched attempts."""

from math import fsum, isfinite

_ARMS = ("state", "prompt", "linked", "witness")
_FLAGS = ("passed", "action_ok", "valid", "over_refusal", "unsupported_answer")
_USAGE = ("cost_cny", "elapsed_ms", "input_tokens")
_FIELDS = {"ordinal", "rep", "arm", *_FLAGS, *_USAGE}
_CONTRASTS = {
    "prompt_on_state": ("state", "prompt"),
    "prompt_on_linked": ("linked", "witness"),
    "selection_on_original": ("state", "linked"),
    "selection_on_focused": ("prompt", "witness"),
}


def _index(rows):
    groups = {}
    for row in rows:
        if type(row) is not dict or not _FIELDS <= row.keys():
            raise ValueError("missing attempt fields")
        arm = row["arm"]
        if type(arm) is not str or arm not in _ARMS:
            raise ValueError("invalid arm")
        for key in ("ordinal", "rep", "input_tokens"):
            if type(row[key]) is not int or row[key] < 0:
                raise ValueError("invalid index or token count")
        if any(type(row[k]) is not bool for k in _FLAGS):
            raise ValueError("invalid outcome flag")
        for key in ("cost_cny", "elapsed_ms"):
            v = row[key]
            if type(v) not in (int, float) or v < 0 or not isfinite(v):
                raise ValueError("invalid measurement")
        group = groups.setdefault((row["ordinal"], row["rep"]), {})
        if arm in group:
            raise ValueError("duplicate arm")
        group[arm] = row
    if not groups or any(len(group) != len(_ARMS) for group in groups.values()):
        raise ValueError("expected complete four-arm groups")
    return list(groups.values())


def _arm(rows):
    n = len(rows)
    counts = {k: sum(r[k] for r in rows) for k in _FLAGS}
    counts["invalid"] = n - counts["valid"]
    totals = {
        "cost_cny": fsum(r["cost_cny"] for r in rows),
        "elapsed_ms": fsum(r["elapsed_ms"] for r in rows),
        "input_tokens": sum(r["input_tokens"] for r in rows),
    }
    return {
        "counts": counts,
        "accuracy": counts["passed"] / n,
        "rates": {k: v / n for k, v in counts.items()},
        "totals": totals,
        "means": {k: v / n for k, v in totals.items()},
        "cost_per_pass_cny": totals["cost_cny"] / counts["passed"] if counts["passed"] else None,
    }


def _contrast(groups, before, after):
    n = len(groups)
    changes = {}
    for key in _FLAGS:
        gained = sum(not g[before][key] and g[after][key] for g in groups)
        lost = sum(g[before][key] and not g[after][key] for g in groups)
        changes[key] = {
            "false_to_true": gained,
            "true_to_false": lost,
            "delta": (gained - lost) / n,
        }
    valid = changes["valid"]
    changes["invalid"] = {
        "false_to_true": valid["true_to_false"],
        "true_to_false": valid["false_to_true"],
        "delta": -valid["delta"],
    }
    return {
        "before": before,
        "after": after,
        "rescued": changes["passed"]["false_to_true"],
        "lost": changes["passed"]["true_to_false"],
        "changes": changes,
        "mean_delta": {k: fsum(g[after][k] - g[before][k] for g in groups) / n for k in _USAGE},
    }


def summarize(rows: list[dict]) -> dict:
    """One vote per observed (question, repetition), including failed attempts.

    Rates use all matched attempts, including for error flags. Changes are
    after minus before. Interaction is witness - linked - prompt + state,
    in rate units for flags and per-attempt units for resource use.
    """
    groups = _index(rows)
    n = len(groups)
    interaction = {
        k: fsum(g["witness"][k] - g["linked"][k] - g["prompt"][k] + g["state"][k] for g in groups)
        / n
        for k in (*_FLAGS, *_USAGE)
    }
    interaction["invalid"] = -interaction["valid"]
    return {
        "pairs": n,
        "arms": {a: _arm([g[a] for g in groups]) for a in _ARMS},
        "contrasts": {k: _contrast(groups, *arms) for k, arms in _CONTRASTS.items()},
        "interaction": interaction,
    }
