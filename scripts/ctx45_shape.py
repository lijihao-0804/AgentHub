"""Content-free first-fault diagnostics. Never modify or rescore a proposal."""

import json
import math
import unicodedata

from scripts import ctx43_score as strict


def conflicting_action(reply: str) -> str | None:
    """Report only a closed action label for otherwise readable cross-field errors.

    Never pass this diagnostic to an executor. In particular a malformed
    decision to write is still invalid, irrespective of its citations.
    """
    if explain(reply) not in ("nonempty_value", "empty_answer"):
        return None
    return json.loads(reply, object_pairs_hook=strict._unique_object)["action"]


def conflict_summary(rows: list[dict]) -> dict[str, int]:
    """Allow only a typed cross-field fault label. Older receipts may lack it."""
    counts = dict.fromkeys(strict._ACTIONS, 0)
    for row in rows:
        action = row.get("conflicting_action")
        if action is None:
            continue
        if type(action) is not str or action not in counts:
            raise ValueError("Unrecognized action diagnostic")
        expected = "empty_answer" if action == "answer" else "nonempty_value"
        if row.get("invalid_reason") != expected:
            raise ValueError("Mismatched action diagnostic")
        counts[action] += 1
    return counts


def explain(reply: str) -> str:
    """Only the original parser can accept. Check refs before attributing a number."""
    if strict._parse(reply) is not None:
        return "valid"
    if type(reply) is not str:
        return "not_text"
    if reply.lstrip().startswith(("```", "~~~")):
        return "fenced"
    try:
        obj = json.loads(reply, object_pairs_hook=strict._unique_object)
    except json.JSONDecodeError as error:
        token = reply[error.pos : error.pos + 1]
        if error.msg.startswith("Unterminated string") or token in ("'", "“", "”", "‘", "’"):
            return "quote_error"
        if error.msg.startswith("Expecting property name") and token.isidentifier():
            return "quote_error"
        return "invalid_json"
    except (ValueError, RecursionError) as error:
        return "duplicate_key" if error.args == ("duplicate JSON key",) else "invalid_json"

    if type(obj) is not dict:
        return "root_type"
    if obj.keys() != {"action", "value", "refs"}:
        return "fields"
    action, value, refs = obj["action"], obj["value"], obj["refs"]
    if type(action) is not str:
        return "action_type"
    if action not in strict._ACTIONS:
        return "action_enum"
    if type(refs) is not list:
        return "refs_type"
    if not refs:
        return "empty_refs"
    if any(type(ref) is not str for ref in refs):
        return "ref_type"
    if any(not strict._EVENT.fullmatch(ref) for ref in refs):
        return "ref_format"
    if len(set(refs)) != len(refs):
        return "duplicate_ref"
    if type(value) is not str:
        if action == "answer" and (
            type(value) is int or (type(value) is float and math.isfinite(value))
        ):
            return "numeric_value"
        return "value_type"
    if strict._HIDDEN.search(value) or any(
        ch != " " and unicodedata.category(ch)[0] in "CZ" for ch in value
    ):
        return "hidden_value"
    if action == "answer" and not value.strip():
        return "empty_answer"
    if action != "answer" and value:
        return "nonempty_value"
    return "other_invalid"
