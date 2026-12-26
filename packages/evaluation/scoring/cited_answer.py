"""Structured citation receipts. Never derive emitted handles from retrieval results."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash


def _object(pairs):
    if len(pairs) != len(dict(pairs)):
        raise ValueError("duplicate response field")
    return dict(pairs)


def valid_handles(values: object, *, allow_empty: bool = False) -> bool:
    return (
        isinstance(values, list)
        and (allow_empty or bool(values))
        and len(values) <= 256
        and all(
            isinstance(value, str) and value and value == value.strip() and len(value) <= 256
            for value in values
        )
        and len(values) == len(set(values))
    )


def project_cited_answer(output: str) -> dict[str, str] | None:
    """Use an exact answer and an unordered, duplicate-free set of opaque handles."""
    if len(output) > 65536:
        return None
    try:
        value = json.loads(output, object_pairs_hook=_object)
        if not isinstance(value, dict) or value.keys() != {"answer", "citation_ids"}:
            return None
        answer = value["answer"]
        ids = value["citation_ids"]
        if (
            not isinstance(answer, str)
            or not answer.strip()
            or not valid_handles(ids, allow_empty=True)
        ):
            return None
        return {
            "answer": canonical_json_hash(answer),
            "citations": canonical_json_hash(sorted(ids)),
        }
    except (ValueError, RecursionError):
        return None


def matches(kind: str, expected: Mapping[str, Any], observation: Mapping[str, Any]) -> bool | None:
    """Missing capture is unknown. A captured response violating the contract fails."""
    field = "answer" if kind == "CITED_ANSWER" else "citations"
    gold = expected.get(field)
    if field == "answer":
        if not isinstance(gold, str) or not gold.strip():
            return None
    elif valid_handles(gold):
        gold = sorted(gold)
    else:
        return None
    if "cited_answer_v1" not in observation:
        return None
    receipt = observation["cited_answer_v1"]
    if receipt is None:
        return False
    if (
        not isinstance(receipt, dict)
        or receipt.keys() != {"answer", "citations"}
        or any(
            not isinstance(h, str) or len(h) != 64 or set(h) - set("0123456789abcdef")
            for h in receipt.values()
        )
    ):
        return None
    return receipt[field] == canonical_json_hash(gold)
