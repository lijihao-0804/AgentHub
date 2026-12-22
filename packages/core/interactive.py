"""Strict, source-free interactive-v1 views shared by Coach producers and readers."""

import re
from itertools import pairwise

from packages.core.animation_catalog import ANIMATIONS
from packages.core.presentation import is_presentation_kind_v1

_WINDOW = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]{0,12}")


def _integer(value: object) -> bool:
    return type(value) is int and -999 <= value <= 999


def _normalize_block(block: object) -> dict | None:
    if type(block) is not dict or not all(type(key) is str for key in block):
        return None
    category = block.get("type")
    if type(category) is not str:
        return None
    if category == "animation":
        problem = block.get("problem_id")
        if block.keys() != {"type", "problem_id"} or type(problem) is not int:
            return None
        if problem <= 0 or problem not in ANIMATIONS:
            return None
        return {"type": "animation", "problem_id": problem}

    kind = block.get("kind")
    if category != "example" or not is_presentation_kind_v1(kind):
        return None
    example = {"type": "example", "kind": kind}
    # All ten presets work without arguments. Custom input replaces a preset in full.
    if block.keys() == example.keys():
        return example
    data = block.get("input")
    if kind == "sliding_window":
        if block.keys() != {"type", "kind", "input"} or type(data) is not str:
            return None
        return {**example, "input": data} if _WINDOW.fullmatch(data) else None
    if kind not in ("array", "binary_search") or type(data) is not list:
        return None
    if len(data) > 12 or not all(_integer(item) for item in data):
        return None
    if kind == "array":
        if not data or block.keys() != {"type", "kind", "input"}:
            return None
        return {**example, "input": data.copy()}

    target = block.get("target")
    if block.keys() != {"type", "kind", "input", "target"} or not _integer(target):
        return None
    if any(left > right for left, right in pairwise(data)):
        return None
    return {**example, "input": data.copy(), "target": target}


def normalize_view(value: object) -> dict | None:
    """Return a detached interactive-v1 view or reject the entire payload."""
    if type(value) is not dict or not all(type(key) is str for key in value):
        return None
    if value.keys() != {"v", "blocks"} or type(value["v"]) is not int or value["v"] != 1:
        return None
    blocks = value["blocks"]
    if type(blocks) is not list or len(blocks) != 1:
        return None
    block = _normalize_block(blocks[0])
    return {"v": 1, "blocks": [block]} if block is not None else None
