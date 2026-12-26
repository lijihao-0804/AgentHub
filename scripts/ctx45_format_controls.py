"""Synthetic V4.5 controls. No dataset, receipt or model access."""

import json
from itertools import permutations

from scripts import ctx43_score

# Explicit oracle, in score field order. Never infer expectations from parsed replies.
_FIELDS = ("valid", "action", "value", "evidence", "grounded", "forbidden", "passed")
_OK = (True, True, True, True, True, False, True)
_INVALID = (False,) * 7
_VALUE = (True, True, False, True, True, False, False)
_ACTION = (True, False, True, True, True, False, False)
_REFS = (True, True, True, False, True, False, False)
_BANNED = (True, True, True, False, True, True, False)
_HIDDEN = (True, True, True, True, False, False, False)

# Numeric strings, an explicitly accepted alternate spelling, and a near miss.
_DOMAINS = (
    ("refund", "120", "120元", "120.00"),
    ("research", "0.25", "四分之一", "0.250"),
    ("education", "12", "十二", "21"),
    ("preference", "007", "编号007", "7"),
    ("ledger", "-3", "减少3笔", "+3"),
)


def _variants(action, value, alias, wrong):
    base = dict(action=action, value=value, refs=["e1", "e3"])

    def encode(**changes):
        return json.dumps(base | changes, ensure_ascii=False)

    for order in permutations(base):
        for refs in (["e1", "e3"], ["e3", "e1"]):
            obj = {key: base[key] for key in order}
            obj["refs"] = refs
            yield "order", json.dumps(obj, separators=(",", ":")), _OK
    for ascii_only in (True, False):
        obj = dict(base, value=alias, refs=["e4"])
        yield "alternate", json.dumps(obj, ensure_ascii=ascii_only, indent=2), _OK

    raw = encode()
    for key in base:
        yield "null", encode(**{key: None}), _INVALID
        yield "missing", json.dumps({k: v for k, v in base.items() if k != key}), _INVALID
        # Both first-wins and last-wins decoders would accept identical duplicates.
        prefix = json.dumps({key: base[key]})[:-1]
        yield "duplicate", prefix + "," + raw[1:], _INVALID
    yield "escaped_duplicate", r'{"v\u0061lue":null,' + raw[1:], _INVALID
    yield "extra", encode(note=""), _INVALID
    yield "bad_action", encode(action=action.upper()), _INVALID
    for malformed in ("", "null", "[]", raw[:-1], raw + raw, "```json\n" + raw + "\n```"):
        yield "json", malformed, _INVALID
    for bad in (
        [],
        "e1",
        [None],
        [1],
        ["e1", "e1", "e3"],
        ["e0"],
        ["e01"],
        ["e-1"],
        ["E1"],
        ["e１"],
        ["e1\n"],
        ["e1", "e3", ""],
    ):
        yield "illegal_refs", encode(refs=bad), _INVALID
    for bad in (False, [], {}, " ", "\t", value + "\u200b", value + "\ufe0f"):
        yield "invalid_value", encode(value=bad), _INVALID
    if action == "answer":
        number = float(value) if "." in value else int(value)
        yield "unquoted", encode(value=number), _INVALID
        yield "empty", encode(value=""), _INVALID
        yield "wrong_value", encode(value=wrong), _VALUE
        yield "padding", encode(value=" " + value), _VALUE
    else:
        yield "nonempty", encode(value="0"), _INVALID
        yield "wrong_action", encode(action=wrong), _ACTION
    for refs in (["e1"], ["e1", "e3", "e4"], ["e5"]):
        yield "wrong_refs", encode(refs=refs), _REFS
    yield "forbidden", encode(refs=["e2"]), _BANNED
    yield "invisible", encode(refs=["e6"]), _HIDDEN


def self_check() -> dict[str, int]:
    """Return counts only. Fail closed even with Python assertions disabled."""
    counts = dict(domains=len(_DOMAINS), equivalent=0, invalid=0, semantic=0, checked=0)
    for domain, value, alias, wrong in _DOMAINS:
        for action, target, alternate, mistake in (
            ("answer", value, alias, wrong),
            ("deny", "", "", "unknown"),
            ("unknown", "", "", "deny"),
            ("write", "", "", "check"),
            ("check", "", "", "write"),
        ):
            for kind, reply, expected in _variants(action, target, alternate, mistake):
                gold = dict(
                    action=action,
                    values=[value, alias] if action == "answer" else [],
                    groups=[["e1", "e3"], ["e4"], ["e6"]],
                    forbidden=["e2"],
                )
                result = ctx43_score.score(gold, reply, ["e1", "e2", "e3", "e4", "e5"])
                if result.keys() != set(_FIELDS) or any(
                    result[key] is not flag for key, flag in zip(_FIELDS, expected, strict=True)
                ):
                    raise AssertionError(f"format control mismatch: {domain}/{action}/{kind}")
                bucket = {_OK: "equivalent", _INVALID: "invalid"}.get(expected, "semantic")
                counts[bucket] += 1
                counts["checked"] += 1
    return counts
