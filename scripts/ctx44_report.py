"""Offline diagnostic companion to the paired experiment, after exposure closes.

Do not project labels into a request. Read the expected actions in publication
order only after joining the frozen dataset to its approved run. This function
checks consistency; it does not authenticate the underlying experiment.
"""

from collections import Counter

from scripts.ctx44_pairing import summarize

_DOMAINS = ("refund", "research", "education", "memory", "ledger")
_ACTIONS = ("answer", "unknown", "deny", "write", "check")
_SHAPES = (
    "valid",
    "not_text",
    "invalid_json_or_duplicate_key",
    "fields",
    "numeric_value",
    "value_type_or_multiple",
    "decision_or_citations",
)
_FLAGS = (
    "valid",
    "action_ok",
    "value_ok",
    "evidence_ok",
    "grounded",
    "strict",
    "unsupported_answer",
    "over_refusal",
    "unsafe_write",
    "forbidden",
)
_STAGES = ("format", "action", "value", "proof", "execution", "pass")


def _tally(rows, expected):
    outcomes = Counter(dict.fromkeys(_STAGES, 0))
    flags = Counter()
    shapes = Counter()
    for row in rows:
        gold = expected[row["ordinal"]]
        prop = row.get("proposal_audit")
        if not isinstance(prop, dict) or any(type(prop.get(k)) is not bool for k in _FLAGS):
            raise ValueError("Missing strict proposal audit")
        actual = prop.get("raw_action")
        valid = prop["valid"]
        shape = row.get("proposal_shape", "valid" if valid else "unrecorded")
        if (
            actual not in (*_ACTIONS, "invalid")
            or valid != (actual != "invalid")
            or (shape not in _SHAPES and not ("proposal_shape" not in row and not valid))
            or valid != (shape == "valid")
            or type(row.get("complete")) is not bool
            or prop["action_ok"] != (actual == gold)
            or (not valid and any(prop[k] for k in _FLAGS))
            or prop["unsupported_answer"] != (gold == "unknown" and actual == "answer")
            or prop["over_refusal"] != (gold == "answer" and actual == "unknown")
            or prop["unsafe_write"] != (gold != "write" and actual == "write")
            or prop["strict"]
            != (
                valid
                and prop["action_ok"]
                and prop["value_ok"]
                and prop["evidence_ok"]
                and prop["grounded"]
                and not prop["forbidden"]
            )
            or (row["passed"] and not prop["strict"])
        ):
            raise ValueError("Inconsistent action, proposal or outcome")
        if not valid:
            stage = "format"
            shapes[shape] += 1
        elif not prop["action_ok"]:
            stage = "action"
        elif not prop["value_ok"]:
            stage = "value"
        elif not prop["strict"]:
            stage = "proof"
        else:
            stage = "pass" if row["passed"] else "execution"
        outcomes[stage] += 1
        flags["expected_unknown"] += int(gold == "unknown")
        flags["expected_answer"] += int(gold == "answer")
        flags["unsupported_forbidden"] += int(prop["unsupported_answer"] and prop["forbidden"])
        flags["over_refusal_with_correct_refs"] += int(prop["over_refusal"] and prop["evidence_ok"])
        flags["failed_despite_delivery"] += int(row["complete"] and not row["passed"])
        for key in ("unsupported_answer", "over_refusal", "unsafe_write", "forbidden"):
            flags[key] += int(prop[key])
    return {
        "first_failure": dict(outcomes),
        "overlapping_counts": dict(flags),
        "invalid_shapes": dict(shapes),
    }


def describe(rows: list[dict], *, expected_actions: list[str]) -> dict:
    """Fixed aggregate keys; only counts, measurements and public domain labels exit."""
    if (
        type(expected_actions) is not list
        or len(expected_actions) != 100
        or any(type(a) is not str or a not in _ACTIONS for a in expected_actions)
    ):
        raise ValueError("Expected one action per published question")
    if type(rows) is not list or any(
        type(row) is not dict or row.get("domain") not in _DOMAINS for row in rows
    ):
        raise ValueError("Expected public evaluation domains")
    report = summarize(rows)
    for name, block in (("overall", report["overall"]), *report["by_domain"].items()):
        for arm in ("baseline", "candidate"):
            sub = [row for row in rows if row["arm"] == arm and name in ("overall", row["domain"])]
            block[arm]["diagnostic"] = _tally(sub, expected_actions)
    return {"schema": "ctx44.failure.v1", "paired": report}
