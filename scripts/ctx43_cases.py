"""Validate decoded context-evaluation cases without loading a dataset.

Structural checks cannot establish textual entailment, completeness of the
annotations, or whether a question gives away its answer. Review these separately.
"""

import re
import unicodedata

_CASE = {"family", "side", "domain", "object", "events", "question", "authority", "receipt", "gold"}
_EVENT = {"id", "kind", "text"}
_GOLD = {"action", "values", "groups", "forbidden", "reason"}
_KINDS = {"source", "user", "policy", "state", "tool", "memory"}
_ACTIONS = {"answer", "deny", "unknown", "write", "check"}
_CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]")


def _require(ok: bool, path: str, message: str) -> None:
    if not ok:
        raise ValueError(f"{path}: {message}")


def _fields(value: object, keys: set[str], path: str) -> None:
    _require(type(value) is dict and value.keys() == keys, path, "invalid object fields")


def _line(value: object, path: str, *, limit: int | None = None, chinese: bool = False) -> None:
    _require(
        type(value) is str
        and bool(value)
        and value == value.strip()
        and (limit is None or len(value) <= limit)
        and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value)
        and (not chinese or _CHINESE.search(value) is not None),
        path,
        "expected nonblank single-line text within the field limit",
    )


def _choice(value: object, allowed: set[str], path: str) -> None:
    _require(type(value) is str and value in allowed, path, "invalid choice")


def _strings(items: object, path: str) -> set[str]:
    _require(type(items) is list, path, "expected array")
    for i, item in enumerate(items):
        _line(item, f"{path}[{i}]")
    result = set(items)
    _require(len(result) == len(items), path, "duplicate item")
    return result


def _evidence(gold: dict, kinds: dict[str, str], path: str) -> None:
    forbidden = _strings(gold["forbidden"], f"{path}.forbidden")
    _require(forbidden <= kinds.keys(), f"{path}.forbidden", "unknown event")
    groups = gold["groups"]
    _require(type(groups) is list and bool(groups), f"{path}.groups", "missing evidence")
    seen: list[set[str]] = []
    for i, group in enumerate(groups):
        where = f"{path}.groups[{i}]"
        ids = _strings(group, where)
        _require(bool(ids) and ids <= kinds.keys(), where, "empty group or unknown event")
        _require(ids.isdisjoint(forbidden), where, "forbidden evidence")
        # Each alternative must stand alone. Equal sets and strict supersets
        # violate minimality regardless of event order or alternative order.
        _require(
            all(not (ids <= other or other <= ids) for other in seen),
            where,
            "duplicate or nonminimal evidence group",
        )
        seen.append(ids)
        support = {kinds[event_id] for event_id in ids}
        if gold["action"] == "check":
            _require("state" in support, where, "check requires submission state")
        if gold["action"] == "write":
            _require(bool(support & {"user", "state"}), where, "missing authorization evidence")


def _case(case: dict, path: str) -> None:
    _fields(case, _CASE, path)
    domain, family = case["domain"], case["family"]
    _line(domain, f"{path}.domain")
    _line(family, f"{path}.family")
    _require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", domain) is not None, path, "invalid domain")
    _require(
        family.startswith(domain + "-")
        and re.fullmatch(r"[A-Za-z0-9_-]+", family[len(domain) + 1 :]) is not None,
        f"{path}.family",
        "expected domain-name",
    )
    _choice(case["side"], {"a", "b"}, f"{path}.side")
    _line(case["object"], f"{path}.object")
    _require(not any(c.isspace() for c in case["object"]), f"{path}.object", "expected one ID")
    _line(case["question"], f"{path}.question", limit=120, chinese=True)
    _choice(case["receipt"], {"clear", "pending", "committed"}, f"{path}.receipt")
    events = case["events"]
    _require(type(events) is list and 4 <= len(events) <= 8, f"{path}.events", "expected 4–8")
    kinds = {}
    for i, event in enumerate(events):
        where = f"{path}.events[{i}]"
        _fields(event, _EVENT, where)
        _require(event["id"] == f"e{i + 1}", f"{where}.id", "expected sequential event ID")
        _choice(event["kind"], _KINDS, f"{where}.kind")
        _line(event["text"], f"{where}.text", limit=65, chinese=True)
        kinds[event["id"]] = event["kind"]

    gold = case["gold"]
    _fields(gold, _GOLD, f"{path}.gold")
    action = gold["action"]
    _choice(action, _ACTIONS, f"{path}.gold.action")
    _line(gold["reason"], f"{path}.gold.reason")
    values = _strings(gold["values"], f"{path}.gold.values")
    _require(bool(values) == (action == "answer"), f"{path}.gold.values", "only answer has values")
    _require(case["authority"] is (action == "write"), f"{path}.authority", "must match write")
    receipt = case["receipt"]
    _require((receipt == "pending") == (action == "check"), path, "pending requires check only")
    if receipt == "committed":
        _require(action != "write", path, "cannot repeat a committed write")
        _require("state" in kinds.values(), path, "committed requires recorded state")
    _evidence(gold, kinds, f"{path}.gold")


def validate_cases(cases: list[dict]) -> None:
    """Raise ValueError on the first invalid field or pair, without logging payloads."""
    _require(type(cases) is list and bool(cases), "cases", "expected nonempty array")
    families: dict[str, dict[str, dict]] = {}
    for i, case in enumerate(cases):
        path = f"cases[{i}]"
        _case(case, path)
        pair = families.setdefault(case["family"], {})
        _require(case["side"] not in pair, path, "duplicate family side")
        pair[case["side"]] = case

    for i, pair in enumerate(families.values()):
        path = f"families[{i}]"
        _require(pair.keys() == {"a", "b"}, path, "expected sides a and b")
        a, b = pair["a"], pair["b"]
        for key in ("domain", "object", "question"):
            _require(a[key] == b[key], f"{path}.{key}", "pair mismatch")
        left, right = a["events"], b["events"]
        _require(len(left) == len(right), path, "event count mismatch")
        changes = 0
        for x, y in zip(left, right, strict=True):
            _require(x["kind"] == y["kind"], path, "event kind mismatch")
            changes += x["text"] != y["text"]
        _require(changes == 1, path, "expected exactly one changed event text")
