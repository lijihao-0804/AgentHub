"""Constrain optional citation edits to an already valid, visible, read-only proposal."""

import json
from copy import deepcopy

from packages.agent_runtime.context.evidence_focus import codes
from scripts.ctx43_score import _parse


def bind_reply(reply, *, events, target, question):
    from scripts.ctx50_minimum import bind

    original = _parse(reply)
    if original is None or original["action"] != "answer":
        return reply
    allowed = {event["id"] for event in events}
    if len(allowed) != len(events) or not set(original["refs"]) <= allowed:
        return reply
    candidate = bind(
        deepcopy(events), target=target, question=question, proposal=deepcopy(original)
    )
    if type(candidate) is not dict:
        raise ValueError("Invalid citation binding")
    checked = _parse(json.dumps(candidate, ensure_ascii=False, allow_nan=False))
    if (
        not checked
        or checked != candidate
        or checked["action"] != original["action"]
        or checked["value"] != original["value"]
        or not set(checked["refs"]) <= allowed
    ):
        raise ValueError("Changed answer or undisclosed evidence")
    if set(checked["refs"]) == set(original["refs"]):
        return reply
    # Validate the witness against this delivery, not the binder's copy.
    # Never replace an entirely unrelated citation set, even if the value
    # accidentally matches. Keep the raw attempt for scoring in every case.
    from scripts.ctx50_minimum import _path, _query

    original_ids, revised_ids = set(original["refs"]), set(checked["refs"])
    if not original_ids & revised_ids:
        return reply
    query = _query(target, question)
    proof = _path(events, *query) if query else None
    value = original["value"]
    if (
        not proof
        or proof[0] != revised_ids
        or proof[1] not in (value, f"“{value}”", f"「{value}」", f'"{value}"')
    ):
        return reply
    for row in events:
        if row["id"] in original_ids - revised_ids and (
            row["kind"] not in ("source", "tool", "memory")
            or codes(row["text"])
            or query[1] in row["text"]
            or value in row["text"]
        ):
            return reply
    return json.dumps(checked, ensure_ascii=False, separators=(",", ":"))
