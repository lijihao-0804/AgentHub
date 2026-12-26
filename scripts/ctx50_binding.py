"""Constrain optional citation edits to an already valid, visible, read-only proposal."""

import json
from copy import deepcopy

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
    return json.dumps(checked, ensure_ascii=False, separators=(",", ":"))
