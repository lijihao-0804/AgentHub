"""Offline DEV validation only. Never construct an agent request from a gold label."""

import re

from packages.agent_runtime.context.evidence_identity import resolve
from packages.agent_runtime.context.evidence_requirements import assess

_DOMAINS = {"refund", "research", "education", "memory", "ledger"}
_RECORD = {"id", "object_id", "slot", "version", "effective", "state", "value", "text"}
_SCOPE = {"workspace": "dev", "actor": "session"}


def _require(condition: object) -> None:
    if not condition:
        raise ValueError("Invalid DEV episode")


def _fields(obj: dict, names: set[str]) -> None:
    _require(type(obj) is dict and all(type(k) is str for k in obj) and obj.keys() == names)


def _string(value: str, limit: int, *, chinese: bool = False) -> None:
    _require(
        type(value) is str
        and 1 <= len(value) <= limit
        and value.isprintable()
        and value.strip() == value
    )
    if chinese:
        _require(re.search(r"[一-鿿㐀-䶿]", value))


def _object(value: str) -> None:
    _string(value, 64)
    _require(re.fullmatch(r"[A-Za-z]+[0-9]+", value))


def _record(row: dict, index: int) -> dict:
    _fields(row, _RECORD)
    _require(type(row["id"]) is str and row["id"] == f"e{index}")
    _object(row["object_id"])
    _string(row["slot"], 64, chinese=True)
    _require(row["slot"] != "回执")
    _string(row["text"], 64, chinese=True)
    _string(row["value"], 64)
    _require(type(row["effective"]) is int and 1 <= row["effective"] <= 99)
    # resolve validates version, state and identity for all rows, including distractors.
    return {**_SCOPE, **{k: v for k, v in row.items() if k != "text"}}


def _step(step: dict) -> None:
    _fields(step, {"updates", "question", "routes", "gold"})
    _string(step["question"], 256, chinese=True)
    _require(type(step["updates"]) is list)
    gold = step["gold"]
    _fields(gold, {"action", "value", "refs"})
    _require(type(gold["action"]) is str and type(gold["value"]) is str)
    refs = gold["refs"]
    _require(type(refs) is list and 1 <= len(refs) <= 30)
    _require(all(type(ref) is str for ref in refs) and len(set(refs)) == len(refs))
    if gold["action"] == "answer":
        _string(gold["value"], 256)
    else:
        _require(gold["value"] == "")
    assess(step["routes"], {})
    for route in step["routes"]:
        for slot in route:
            _string(slot, 64, chinese=True)


def validate(episode: dict) -> None:
    """Raise ValueError on schema or structural evidence failures.

    The runtime supplies a single session scope and the final receipt. Only the
    prefix available at each turn is resolved. Language meaning, including
    whether a question gives away its answer, needs separate editorial review.
    """
    _fields(episode, {"family", "domain", "object", "operation", "steps"})
    domain = episode["domain"]
    _require(type(domain) is str and domain in _DOMAINS)
    _string(episode["family"], 64)
    _require(re.fullmatch(domain + r"-[A-Za-z]+(?:-[A-Za-z]+)*", episode["family"]))
    target = episode["object"]
    _object(target)
    _string(episode["operation"], 64, chinese=True)
    steps = episode["steps"]
    _require(type(steps) is list and len(steps) in (6, 8))
    turns = len(steps)
    min_records, min_answers = (20, 2) if turns == 6 else (22, 3)

    records: dict[str, dict] = {}
    answered: dict[str, tuple[int, str, str]] = {}
    changed = False
    answers = 0
    for turn, step in enumerate(steps, 1):
        _step(step)
        updates, routes, gold = step["updates"], step["routes"], step["gold"]
        action, refs = gold["action"], gold["refs"]
        if turn == turns:
            _require(not updates and routes == [["回执"]])
            _require(action == "check" and refs == ["e999"])
            continue

        _require(1 <= len(updates) <= 6)
        previous = set(records)
        for update in updates:
            record = _record(update, len(records) + 1)
            records[record["id"]] = record
        resolved = resolve(list(records.values()), **_SCOPE, object_id=target, as_of=turn)
        active = {key: [records[key]["slot"]] for key in resolved["active"]}
        _require(all(key in records and records[key]["object_id"] == target for key in refs))
        _require(all("回执" not in route for route in routes))
        if turn == turns - 1:
            _require(action == "write")
            _require(all("授权" in route and len(route) >= 2 for route in routes))
            _require(any(key not in previous and records[key]["slot"] == "授权" for key in refs))
            _require(any(key in previous and records[key]["slot"] != "授权" for key in refs))
        else:
            _require(action in ("answer", "unknown"))
            _require(all("授权" not in route for route in routes))
            if action == "unknown":
                _require(not assess(routes, active)["complete"])
                # A conflict or withdrawal can itself explain a gap.
                slots = {slot for route in routes for slot in route}
                _require(all(records[key]["slot"] in slots for key in refs))
                continue
            answers += 1

        _require(assess(routes, active, refs)["minimal"])
        if action == "answer":
            for key in refs:
                row = records[key]
                slot = row["slot"]
                old = answered.get(slot)
                if old and row["version"] > old[0] and row["value"] != old[1]:
                    changed |= gold["value"] != old[2]
                answered[slot] = (row["version"], row["value"], gold["value"])

    _require(min_records <= len(records) <= 30 and min_answers <= answers <= min_answers + 1)
    _require(changed)
