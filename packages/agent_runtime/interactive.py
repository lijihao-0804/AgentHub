"""Private response side channel. No renderer state in event payloads or checkpoints."""

import json

from packages.agent_runtime.visible_table import visible_table
from packages.core.animation_catalog import show_animation
from packages.core.interactive import PresentationStatus, normalize_view
from packages.core.interactive_graph import graph_steps
from packages.core.interactive_intent import (
    matches_input,
    requested_data_component,
    unsupported_view_requested,
    without_declined_format,
)
from packages.core.interactive_literal import literal_view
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
    compact = "".join(question.split())
    if without_declined_format(compact) != compact and (kind := requested_data_component(question)):
        if any(block["type"] != kind for block in view["blocks"]):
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


def resolve_delivery(
    choice: str | None,
    problem: int | None,
    question: str,
    body: str,
    *,
    requested: str | None,
    saw_control: bool,
    declined: bool,
    standalone: bool,
) -> tuple[dict | None, str]:
    """Persist a fixed outcome code, never the provider's private header."""
    if requested is not None and problem is None:
        # Bind an authored data layout to this exact turn again at delivery.
        view = literal_view(question) if standalone else None
        if not view or decode_envelope(requested) != view:
            return None, "input_mismatch"
        return view, "literal"
    source = requested or choice
    if source is not None:
        view = resolve_interactive(source, problem, question)
        if view is not None:
            return view, "accepted"
        # Reclassify errors only on the uncommon rejection path.
        if normalize_view(decode_envelope(source)) is None:
            return None, "schema_rejected"
        return None, "input_mismatch"
    if saw_control:
        return None, "declined" if declined else "control_rejected"
    if standalone and problem is None:
        table = visible_table(question, body)
        if table:
            return table, "visible_table"
    return None, "header_absent"


def delivery_status(reason: str, question: str, problem: int | None) -> PresentationStatus:
    """Freeze the public outcome at generation, separately from private diagnostics."""
    if reason in ("accepted", "literal", "visible_table"):
        return "delivered"
    if reason in ("control_rejected", "schema_rejected", "input_mismatch"):
        return "invalid"
    if reason == "not_negotiated":
        return "not_requested"
    if unsupported_view_requested(question, problem):
        return "unsupported"
    return "planned_missing"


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
