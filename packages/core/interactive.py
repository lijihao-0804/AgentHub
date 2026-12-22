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


def _index(value: object, size: int) -> bool:
    return type(value) is int and 0 <= value < size


def _normalize_trace(block: dict) -> dict | None:
    if block.keys() != {"type", "title", "frames"} or not valid_label(block["title"], 48):
        return None
    frames = block["frames"]
    if type(frames) is not list or not 2 <= len(frames) <= 12:
        return None
    clean = []
    for frame in frames:
        if type(frame) is not dict or not all(type(key) is str for key in frame):
            return None
        if frame.keys() != {"caption", "cells", "active"} or not valid_label(frame["caption"], 80):
            return None
        cells, active = frame["cells"], frame["active"]
        if type(cells) is not list or not 1 <= len(cells) <= 12 or not _index(active, len(cells)):
            return None
        if not all(_data_integer(cell) or valid_label(cell, 24) for cell in cells):
            return None
        clean.append({"caption": frame["caption"], "cells": cells.copy(), "active": active})
    return {"type": "trace", "title": block["title"], "frames": clean}


def _normalize_graph(block: dict) -> dict | None:
    # Computed steps belong only to the server's GET projection.
    if block.keys() != {"type", "title", "nodes", "edges", "start"}:
        return None
    nodes, edges, start = block["nodes"], block["edges"], block["start"]
    if not valid_label(block["title"], 48) or type(nodes) is not list or not 2 <= len(nodes) <= 8:
        return None
    if not all(valid_label(node, 12) for node in nodes) or len(set(nodes)) != len(nodes):
        return None
    if not _index(start, len(nodes)) or type(edges) is not list or not 1 <= len(edges) <= 16:
        return None
    seen = set()
    for edge in edges:
        if type(edge) is not list or len(edge) != 3:
            return None
        src, dst, weight = edge
        if not _index(src, len(nodes)) or not _index(dst, len(nodes)):
            return None
        if type(weight) is not int or not 0 <= weight <= 999:
            return None
        if src == dst or (src, dst) in seen:
            return None
        seen.add((src, dst))
    return {
        "type": "graph",
        "title": block["title"],
        "nodes": nodes.copy(),
        "edges": [edge.copy() for edge in edges],
        "start": start,
    }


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
    if not _labels(items, 12, unique=False) or not _index(active, len(items)):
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
    if category == "trace":
        return _normalize_trace(block)
    if category == "graph":
        return _normalize_graph(block)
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
        if block["type"] in ("animation", "example", "trace", "graph"):
            if has_demo:
                return None
            has_demo = True
        clean.append(block)
    result = {"v": 1, "blocks": clean}
    # The bounded first line has room for 12,288 code points including [[ui:...]] and LF.
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > 12_280:
        return None
    return result


# Hard veto a fixed example for explicit substitutions. Semantic composition
# and choosing the actual technique remain the model's responsibility.
_CUSTOM = re.compile(
    r"自定义|自选数据|换成|改用|(?:别|不用|不要)(?:用|播放)?(?:原题|预设|默认)"
    r"|(?:用|按|换|拿|试|输入|改|看|数组|初始值|序列|字符串).{0,16}[\[「“][^]\n」”]{0,150}[]」”]"
    r"|\[\s*[+-]?\d{1,9}\s*[,，、]"
    r"|(?:采用|使用|请用|要求用|指定|换用|用)(?:一个)?(?:大顶堆|小顶堆|最大堆|最小堆|优先队列|桶排序)"
    r"|(?:设|取|用|容量|上限|大小|capacity)\s*(?:为|=|是|成|改成|改为)?\s*\d+\s*(?:的|来|演示|$)",
    re.I,
)


def custom_requested(text: str) -> bool:
    """Do not silently swap a learner's requested data for a public preset."""
    text = unicodedata.normalize("NFKC", text)
    if re.search(r"(?:先|同时|也|另).{0,16}原题动画", text) and re.search(
        r"表格|柱图|柱状图|步骤序列", text
    ):
        return False
    return bool(_CUSTOM.search(text))
