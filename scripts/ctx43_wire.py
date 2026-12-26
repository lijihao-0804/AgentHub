"""Separate the authorized public history from the evaluator's private ID map."""

import re
from copy import deepcopy
from random import Random

_ORIGINAL = re.compile(r"[en][1-9][0-9]*")
_PUBLIC = re.compile(r"e[1-9][0-9]*")
_KINDS = {"user", "policy", "state", "tool", "memory", "source"}


def _text(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("Expected nonempty public text")
    return value


def prepare(
    case: dict, events: list[dict], *, seed: int, stable_layout: bool = False
) -> tuple[dict, dict]:
    """Renumber the entire authorized timeline once, before any strategy runs.

    Pass only the first result to strategies. Never supplement events from case.
    """
    if type(case) is not dict or type(events) is not list or type(seed) is not int:
        raise ValueError("Invalid projection inputs")
    labels = [f"e{i}" for i in range(1, len(events) + 1)]
    Random(seed).shuffle(labels)
    mapping = {}
    projected = []
    for event in events:
        if type(event) is not dict or event.keys() != {"id", "kind", "text"}:
            raise ValueError("Invalid event fields")
        original, kind = _text(event["id"]), _text(event["kind"])
        if not _ORIGINAL.fullmatch(original) or original in mapping or kind not in _KINDS:
            raise ValueError("Invalid or duplicate event identity or invalid kind")
        mapping[original] = ""
        projected.append({"id": original, "kind": kind, "text": _text(event["text"])})
    # Position changes must not independently change citation identifiers.
    mapping = dict(zip(sorted(mapping) if stable_layout else mapping, labels, strict=True))
    for event in projected:
        event["id"] = mapping[event["id"]]
    return {
        "object": _text(case.get("object")),
        "question": _text(case.get("question")),
        "events": projected,
    }, mapping


def remap_gold(gold: dict, mapping: dict) -> dict:
    """Translate original references exactly once, preserving all alternatives."""
    if (
        type(mapping) is not dict
        or any(
            type(old) is not str
            or not _ORIGINAL.fullmatch(old)
            or type(new) is not str
            or not _PUBLIC.fullmatch(new)
            for old, new in mapping.items()
        )
        or len(set(mapping.values())) != len(mapping)
    ):
        raise ValueError("Invalid event mapping")

    def translate(refs: list[str]) -> list[str]:
        if type(refs) is not list or any(type(r) is not str or r not in mapping for r in refs):
            raise ValueError("Unmapped evidence reference")
        return [mapping[r] for r in refs]

    if type(gold) is not dict or type(gold.get("groups")) is not list or not gold["groups"]:
        raise ValueError("Missing evidence groups")
    result = deepcopy(gold)
    result["groups"] = [translate(group) for group in gold["groups"]]
    result["forbidden"] = translate(gold.get("forbidden"))
    return result
