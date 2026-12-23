"""Private response side channel. No renderer state in event payloads or checkpoints."""

import json

from packages.core.animation_catalog import show_animation
from packages.core.interactive import normalize_view
from packages.core.interactive_graph import graph_steps
from packages.core.interactive_intent import matches_input
from packages.core.presentation import PROBLEM_BY_KIND


def _unique(items: list[tuple[str, object]]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate property")
    return result


def _invalid_number(_: str):
    raise ValueError("non-integral number")


def decode_envelope(choice: str | None) -> dict | None:
    """Require a nonempty, unambiguous object before trusting a header boundary."""
    if not choice or len(choice) > 12288:
        return None
    try:
        value = json.loads(
            choice,
            object_pairs_hook=_unique,
            parse_float=_invalid_number,
            parse_constant=_invalid_number,
        )
    except (ValueError, RecursionError):
        return None
    return value if type(value) is dict and value else None


def resolve_interactive(choice: str | None, problem: int | None, question: str = "") -> dict | None:
    value = decode_envelope(choice)
    if value is None:
        return None
    view = normalize_view(value)
    if view is None:
        return None
    for i, block in enumerate(view["blocks"]):
        if not matches_input(question, block):
            return None
        if block["type"] == "animation":
            actual = block["problem_id"]
            if problem is not None and problem != actual:
                return None
            resolved = show_animation(actual)
            if resolved is None:
                return None
            view["blocks"][i] = resolved
        elif block["type"] == "example":
            if problem is not None and PROBLEM_BY_KIND[block["kind"]] != problem:
                return None
    return view


def project_interactive(value: object) -> dict | None:
    """Recompute verified steps from the stored input, never trust a model trace as a receipt."""
    view = normalize_view(value)
    if view is None:
        return None
    for block in view["blocks"]:
        if block["type"] == "graph":
            block["steps"] = graph_steps(block)
    # Only the model-authored header counts against the limit. The projection
    # adds at most eight snapshots of eight distances and parents.
    return view
