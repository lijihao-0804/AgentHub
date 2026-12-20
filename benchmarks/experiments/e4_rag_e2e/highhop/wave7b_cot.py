"""Offline Wave 7B CoT prompt and JSON contract.

This module has no provider or filesystem side effects.  It is separate from the
historical paid runner so the historical receipt semantics remain unchanged.
"""

from __future__ import annotations

import json
from typing import Any

PROMPT_SUFFIX = (
    " Return exactly one JSON object and no markdown or other text. The object "
    'must have exactly these keys: "evidence_chain", "answer", "unanswerable", '
    'and "cited_chunk_ids". "evidence_chain" is an array of concise evidence '
    "statements grounded in the supplied passages. "
    '"answer" is a string, "unanswerable" is a boolean, and "cited_chunk_ids" '
    "is an array of supplied chunk IDs."
)

REQUIRED_KEYS = frozenset({"evidence_chain", "answer", "unanswerable", "cited_chunk_ids"})


def corrected_cot_prompt(system_prompt: str) -> str:
    """Return the reusable corrected instruction appended to a system prompt."""
    if not isinstance(system_prompt, str) or not system_prompt:
        raise ValueError("system_prompt must be a non-empty string")
    return system_prompt.rstrip() + PROMPT_SUFFIX


def parse_cot_response(content: Any, *, finish_reason: Any = "stop") -> dict[str, Any]:
    """Parse the strict Wave 7B response contract without exposing content.

    The returned object is safe for diagnostics: it contains only validation
    flags and the answer value.  A non-stop finish reason is always invalid.
    """
    result = {
        "finish_reason": finish_reason,
        "valid": False,
        "truncated": finish_reason == "length",
        "format": "empty" if not isinstance(content, str) or not content else "invalid_json",
        "answer": "",
    }
    if finish_reason != "stop" or not isinstance(content, str) or not content:
        return result
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return result
    if isinstance(parsed, dict):
        result["format"] = "json_object"
    elif isinstance(parsed, list):
        result["format"] = "json_array"
    else:
        result["format"] = "json_scalar"
    if (
        isinstance(parsed, dict)
        and set(parsed) == REQUIRED_KEYS
        and isinstance(parsed["evidence_chain"], list)
        and all(isinstance(item, str) and item.strip() for item in parsed["evidence_chain"])
        and isinstance(parsed["answer"], str)
        and type(parsed["unanswerable"]) is bool
        and isinstance(parsed["cited_chunk_ids"], list)
        and all(isinstance(item, str) and item for item in parsed["cited_chunk_ids"])
    ):
        result["valid"] = True
        result["answer"] = "" if parsed["unanswerable"] else parsed["answer"]
    return result
