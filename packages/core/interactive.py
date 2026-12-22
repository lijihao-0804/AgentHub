"""Strict, source-free interactive-v1 views shared by Coach producers and readers."""

import json
import re
import unicodedata
from itertools import pairwise

from packages.core.animation_catalog import ANIMATIONS
from packages.core.presentation import is_presentation_kind_v1

_WINDOW = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]{0,12}")
# Printable Unicode also includes blank fillers and invisible variation selectors.
_UNSAFE = re.compile(
    r"[<>\x60\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    r"\U000e0100-\U000e01ef]|\[\[|\]\]|\]\s*\(|(?<!\w)\[[^]]+\]\s*\[|^\[[^]]+\]\s*:"
    r"|//|\\\\|www\.|(?:^|[^a-z0-9+.-])[a-z][a-z0-9+.-]*:(?=[!-~])"
    r"|(?:^|[^a-z0-9+.-])(?:https?|ftp|file|data|javascript|vbscript|mailto|tel|blob)\s*:"
    r"|(?:[a-z0-9-]+\.)+[a-z]{2,}\b|(?:\d{1,3}\.){3}\d{1,3}"
    r"|\b(?:on[a-z]+\s*=|(?:alert|prompt|confirm|eval|function|setTimeout)\s*\()"
    r"|&(?:lt|gt|#(?:0*6[02]|x0*3[ce]));",
    re.IGNORECASE | re.ASCII,
)


def valid_label(s: object, limit: int) -> bool:
    """Check plain, single-line display text without changing its code points."""
    if type(s) is not str or not 1 <= len(s) <= limit or s != s.strip():
        return False
    if any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in s):
        return False
    return not (_UNSAFE.search(s) or _UNSAFE.search(unicodedata.normalize("NFKC", s)))


def _labels(items: object, maximum: int, *, unique: bool) -> bool:
    return (
        type(items) is list
        and 1 <= len(items) <= maximum
        and all(valid_label(item, 32) for item in items)
        and (not unique or len(set(items)) == len(items))
    )


def _data_integer(value: object) -> bool:
    return type(value) is int and -999_999 <= value <= 999_999


def _normalize_data(block: dict) -> dict | None:
    if not valid_label(block.get("title"), 48):
        return None
    header = {"type": block["type"], "title": block["title"]}
    if block["type"] == "table":
        if block.keys() != {"type", "title", "columns", "rows"}:
            return None
        columns, rows = block["columns"], block["rows"]
        if (
            not _labels(columns, 5, unique=True)
            or type(rows) is not list
            or not 1 <= len(rows) <= 8
        ):
            return None
        for row in rows:
            if type(row) is not list or len(row) != len(columns):
                return None
            if not all(_data_integer(cell) or valid_label(cell, 64) for cell in row):
                return None
        return {**header, "columns": columns.copy(), "rows": [row.copy() for row in rows]}

    if block["type"] == "bars":
        if block.keys() != {"type", "title", "labels", "values"}:
            return None
        labels, values = block["labels"], block["values"]
        if not _labels(labels, 10, unique=True) or type(values) is not list:
            return None
        if len(values) != len(labels) or not all(_data_integer(n) for n in values):
            return None
        return {**header, "labels": labels.copy(), "values": values.copy()}

    if block.keys() != {"type", "title", "items", "active"}:
        return None
    items, active = block["items"], block["active"]
    if (
        not _labels(items, 12, unique=False)
        or type(active) is not int
        or not 0 <= active < len(items)
    ):
        return None
    return {**header, "items": items.copy(), "active": active}


def _integer(value: object) -> bool:
    return type(value) is int and -999 <= value <= 999


def _normalize_block(block: object) -> dict | None:
    if type(block) is not dict or not all(type(key) is str for key in block):
        return None
    category = block.get("type")
    if type(category) is not str:
        return None
    if category in ("table", "bars", "sequence"):
        return _normalize_data(block)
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
    if type(blocks) is not list or not 1 <= len(blocks) <= 4:
        return None
    clean = []
    has_demo = False
    for raw in blocks:
        block = _normalize_block(raw)
        if block is None:
            return None
        if block["type"] in ("animation", "example"):
            if has_demo:
                return None
            has_demo = True
        clean.append(block)
    result = {"v": 1, "blocks": clean}
    # The bounded first line has room for 12,288 code points including [[ui:...]] and LF.
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > 12_280:
        return None
    return result
