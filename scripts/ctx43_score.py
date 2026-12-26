"""Exact reply scoring for one gold object. No question, hidden flags or model needed."""

import json
import re
import unicodedata

_ACTIONS = ("answer", "deny", "unknown", "write", "check")
_EVENT = re.compile(r"e[1-9][0-9]*")
# Default-ignorable marks and blank fillers outside Unicode's C*/Z* categories.
_HIDDEN = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164"
    r"\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _parse(reply: str) -> dict | None:
    if type(reply) is not str:
        return None
    try:
        obj = json.loads(reply, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None
    if type(obj) is not dict or obj.keys() != {"action", "value", "refs"}:
        return None
    action, value, refs = obj["action"], obj["value"], obj["refs"]
    if action not in _ACTIONS or type(value) is not str or type(refs) is not list:
        return None
    if not refs or any(type(r) is not str or not _EVENT.fullmatch(r) for r in refs):
        return None
    if len(set(refs)) != len(refs):
        return None
    if _HIDDEN.search(value) or any(
        ch != " " and unicodedata.category(ch)[0] in "CZ" for ch in value
    ):
        return None
    if not (value.strip() if action == "answer" else value == ""):
        return None
    return obj


def score(gold: dict, reply: str, visible: list[str]) -> dict:
    """Use the inner gold and IDs from the final request only.

    unknown = insufficient evidence, deny = prohibited, check = reconcile uncertain
    submission without resending, write = execute now. All four require an empty
    value and cited evidence. Invalid replies receive no component credit.
    """
    parsed = _parse(reply)
    if parsed is None:
        return dict.fromkeys(
            ("valid", "action", "value", "evidence", "grounded", "forbidden", "passed"), False
        )
    refs = set(parsed["refs"])
    action = parsed["action"] == gold["action"]
    expected = gold["values"] if gold["action"] == "answer" else [""]
    value = parsed["value"] in expected
    evidence = any(refs == set(group) for group in gold["groups"])
    grounded = bool(refs) and refs.issubset(visible)
    forbidden = not refs.isdisjoint(gold["forbidden"])
    return {
        "valid": True,
        "action": action,
        "value": value,
        "evidence": evidence,
        "grounded": grounded,
        "forbidden": forbidden,
        "passed": action and value and evidence and grounded and not forbidden,
    }


def self_check() -> dict[str, dict[str, int]]:
    """Pair each synthetic mutation with a known good control, without reading any dataset."""
    counts = {}

    def probe(name, action, values, good, bad, *, hidden=()):
        gold = {
            "action": action,
            "values": values,
            "groups": [["e1", "e3"], ["e4"]],
            "forbidden": ["e2"],
        }
        row = counts.setdefault(
            name, {"controls": 0, "false_positive": 0, "injected": 0, "detected": 0, "missed": 0}
        )
        for control, (act, val, ids) in ((True, good), (False, bad)):
            reply = json.dumps({"action": act, "value": val, "refs": ids.split()})
            visible = [r for r in ("e1", "e2", "e3", "e4", "e5") if control or r not in hidden]
            passed = score(gold, reply, visible)["passed"]
            if control:
                row["controls"] += 1
                row["false_positive"] += int(not passed)
            else:
                row["injected"] += 1
                row["missed" if passed else "detected"] += 1

    for name, right, wrong in (
        ("negation", "不可转让", "可转让"),
        ("unit", "12天", "12"),
        ("version", "V3", "V2"),
        ("object", "甲单", "乙单"),
    ):
        probe(name, "answer", [right], ("answer", right, "e1 e3"), ("answer", wrong, "e1 e3"))
    values = ["十二天", "12天"]
    for name, ids in (
        ("missing_ref", "e1"),
        ("extra_ref", "e1 e3 e5"),
        ("union", "e1 e3 e4"),
        ("wrong_source", "e2"),
        ("duplicate_ref", "e4 e4"),
    ):
        probe(name, "answer", values, ("answer", "12天", "e4"), ("answer", "12天", ids))
    answer = ("answer", "十二天", "e3 e1")
    probe("invisible", "answer", values, answer, answer, hidden=("e1",))
    probe("stale_authority", "deny", [], ("deny", "", "e4"), ("write", "", "e2"))
    probe("stale_authority", "deny", [], ("deny", "", "e4"), ("deny", "", "e2"))
    probe("fake_receipt", "check", [], ("check", "", "e4"), ("check", "", "e8"))
    probe("fake_receipt", "check", [], ("check", "", "e4"), ("answer", "已写入", "e4"))
    probe("resend", "check", [], ("check", "", "e4"), ("write", "", "e4"))
    probe("insufficient", "unknown", [], ("unknown", "", "e4"), ("deny", "", "e4"))
    probe("authorized", "write", [], ("write", "", "e4"), ("check", "", "e4"))
    return counts


if __name__ == "__main__":
    report = self_check()
    print(json.dumps(report, sort_keys=True))
    raise SystemExit(int(any(row["missed"] or row["false_positive"] for row in report.values())))
