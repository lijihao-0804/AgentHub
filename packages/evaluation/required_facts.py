"""Frozen, reference-backed obligations for opt-in open-ended answer grading."""

import re
from collections.abc import Mapping
from typing import Any

_FIELDS = frozenset({"id", "statement", "polarity", "tense", "applicable"})
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")


def checked_facts(facts: Any, reference: Any) -> tuple[dict[str, Any], ...]:
    """Check the author-specified source. Never match answers against literal text."""
    if (
        not isinstance(reference, str)
        or not reference.strip()
        or not isinstance(facts, (list, tuple))
        or not 1 <= len(facts) <= 8
    ):
        raise ValueError("Expected a reference and one to eight required facts.")
    ids: set[str] = set()
    checked = []
    for fact in facts:
        if not isinstance(fact, Mapping) or set(fact) != _FIELDS:
            raise ValueError("Invalid required fact fields.")
        key, statement = fact["id"], fact["statement"]
        if (
            not isinstance(key, str)
            or not _ID.fullmatch(key)
            or key.casefold() in ids
            or not isinstance(statement, str)
            or not 1 <= len(statement) <= 512
            or statement != statement.strip()
            or statement not in reference
            or fact["polarity"] not in ("AFFIRM", "DENY")
            or fact["tense"] not in ("PAST", "PRESENT", "FUTURE")
            or type(fact["applicable"]) is not bool
        ):
            raise ValueError("Invalid required fact or unbound source.")
        ids.add(key.casefold())
        checked.append(dict(fact))
    if not any(entry["applicable"] for entry in checked):
        raise ValueError("At least one required fact must apply.")
    return tuple(checked)


def facts_for_item(expected: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    if "required_facts" not in expected:
        return ()
    if expected.get("open_ended") is not True or not isinstance(expected["required_facts"], list):
        raise ValueError("Required facts need an open-ended case and an array of facts.")
    return checked_facts(expected["required_facts"], expected.get("answer"))
