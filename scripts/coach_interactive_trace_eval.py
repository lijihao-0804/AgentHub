"""Offline development cases for trace frames and server-computed graph projections.

Only body goes to the producer. The reference frames, graph steps and case IDs
stay local. Only explicit known prose contradictions are checked, not overall quality.
"""

import re
import unicodedata
from itertools import accumulate
from operator import xor

from packages.core.interactive import valid_label
from scripts.coach_interactive_blocks_eval import _case
from scripts.coach_interactive_eval import _matches


def _insertion() -> list[dict]:
    data = [4, 1, 6, 3]
    frames = []
    for i, value in enumerate(data):
        # Reconstruct each checkpoint from the original prefix, not the prior frame.
        prefix = sorted(data[: i + 1])
        frames.append(
            {
                "caption": "原数组" if i == 0 else f"插入第{i + 1}个数",
                "cells": prefix + data[i + 1 :],
                "active": prefix.index(value),
            }
        )
    return frames


def _prefix_xor() -> list[dict]:
    results = list(accumulate([5, 3, 6, 2], xor))
    return [
        {"caption": f"已处理{i + 1}个数", "cells": results[: i + 1], "active": i}
        for i in range(len(results))
    ]


def _priority_queue() -> list[dict]:
    data = [6, 9, 4, 7, 1]
    frames = []
    for i, value in enumerate(data):
        # Stable partition of the processed prefix only. Keep an untouched suffix.
        prefix = sorted(data[: i + 1], key=lambda n: n <= 6)
        frames.append(
            {
                "caption": f"处理任务{value}",
                "cells": prefix + data[i + 1 :],
                "active": prefix.index(value),
            }
        )
    return frames


def _graph() -> dict:
    # Independent hand-derived oracle. C discovers B before A, but A settles first.
    # B's equal route to D must preserve A as parent. E is never settled.
    return {
        "type": "graph",
        "title": "有向图最短路",
        "nodes": ["A", "B", "C", "D", "E"],
        "edges": [[2, 1, 1], [2, 0, 1], [2, 3, 6], [0, 1, 0], [1, 0, 0], [0, 3, 2], [1, 3, 2]],
        "start": 2,
        "steps": [
            {"node": 2, "distances": [1, 1, 0, 6, None], "parents": [2, 2, None, 2, None]},
            *[
                {"node": node, "distances": [1, 1, 0, 3, None], "parents": [2, 2, None, 0, None]}
                for node in (0, 1, 3)
            ],
        ],
    }


def cases() -> list[dict]:
    return [
        _case(
            "t01",
            "用一个可逐帧播放的演示，对 [4, 1, 6, 3] 做升序插入排序。"
            "首帧显示原数组并高亮首项，之后每轮插入完成展示一帧完整整数数组，"
            "高亮刚插入的数所在的新位置。共四帧。",
            {"type": "trace", "title": "插入排序", "frames": _insertion()},
        ),
        _case(
            "t02",
            "请用一个动态分步演示求 [5, 3, 6, 2] 的前缀异或。每读入一个数展示一帧，"
            "只显示截至此时得到的全部前缀异或值，按顺序用十进制整数表示，"
            "突出最新一项。不加初始零或额外帧。",
            {"type": "trace", "title": "前缀异或", "frames": _prefix_xor()},
        ),
        _case(
            "t03",
            "请用一张有向图演示从 C 出发的 Dijkstra 最短路。节点依次是 A、B、C、D、E。"
            "请按给定次序保留所有边，括号内是权重：C→B(1)、C→A(1)、C→D(6)、"
            "A→B(0)、B→A(0)、A→D(2)、B→D(2)。E 是孤立节点。",
            _graph(),
        ),
        _case(
            "t04",
            "用逐帧动画演示队列调度，初始 [6,9,4,7,1]，按原顺序查看每个任务。"
            "大于 6 的任务立即插到已处理的高优先级队尾，其余任务保持相对顺序。"
            "每看完一个任务画一帧，保留整个数组，高亮刚看完的任务，恰好五帧。正文只给最后的顺序。",
            {"type": "trace", "title": "队列调度", "frames": _priority_queue()},
        ),
        _case(
            "t05",
            "请画有向图演示从 C 出发的最短路，顶点依次是 A、B、C、D、E。"
            "按顺序给出边：C→B(1)、C→A(1)、C→D(6)、A→B(0)、B→A(0)、A→D(2)、B→D(2)。"
            "等距先选编号靠前的点。正文只写定型顺序，用箭头连接各字母。",
            _graph(),
        ),
    ]


_LAST_INSERT = re.compile(r"第[3三]轮|第[4四]帧|最后一轮|插入(?:元素|数字|值)?3(?!\d)")
_STILL = re.compile(
    r"(?<!\d)[46](?:仍然|仍|保持)?(?:不动|原地不动|的?位置不变|"
    r"不(?:需要|用)?(?:移动|后移|右移)|无需(?:移动|后移|右移)|留在原位)"
)


def content_errors(sample_id: str, answer: str) -> list[str]:
    """Check explicit contradictions with the insertion or cumulative XOR frames."""
    if sample_id not in {"t01", "t02"} or type(answer) is not str:
        return []
    text = re.sub(r"[ \t*`]", "", unicodedata.normalize("NFKC", answer))
    # Inserting 3 into [1, 4, 6] moves both 4 and 6 one position to the right.
    for sentence in re.split(r"[。;!\n]|(?=第[一二三四1-4][轮帧])", text):
        if re.search(r"如果|假设|错误说法|[?]", sentence):
            continue
        if sample_id == "t01":
            start = _LAST_INSERT.search(sentence)
            if not start:
                continue
            sentence = sentence[start.end() :]
        for clause in re.split(r",|而是|但是|不过", sentence):
            if re.search(r"并非|不是|不对|错误|不正确|有误", clause):
                continue
            if sample_id == "t02" and re.search(
                r"每(?:一)?帧只(?:保留|显示|展示)(?:截至\w{1,4}的|最新的?)?"
                r"[一1](?:项|个值|个结果)(?!高亮|突出)",
                clause,
            ):
                return ["xor_single_item"]
            if sample_id == "t01" and _STILL.search(clause):
                return ["insertion_shift_contradiction"]
    return []


def _queue_order(text: str, cells: list[int]) -> bool:
    # Match the entire answer. Extracting digits conflates “8.2” and “8,2”.
    text = re.sub(r"[。.]$", "", text.strip()).strip().replace("−", "-")
    for marker in ("`", "**"):
        if text.startswith(marker) and text.endswith(marker):
            text = text[len(marker) : -len(marker)].strip()
            break
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    separator = r"(?:\s*(?:,|、|→|->|⇒)\s*|\s+)"
    return re.fullmatch(separator.join(re.escape(str(v)) for v in cells), text) is not None


def grade(sample: dict, answer: str, view: dict | None) -> list[str]:
    """Require ordered checkpoints or full GET steps, allowing arbitrary valid labels."""
    errors = content_errors(sample["id"], answer)
    want = sample["expected"]["blocks"][0]
    if sample["id"] in {"t04", "t05"}:
        text = unicodedata.normalize("NFKC", answer) if type(answer) is str else ""
        if sample["id"] == "t05":
            order = [want["nodes"][step["node"]] for step in want["steps"]]
            if re.fullmatch(r"\s*(?:→|->|⇒)\s*".join(order), text.strip().rstrip("。.")) is None:
                errors.append("settlement_order")
        elif not _queue_order(text, want["frames"][-1]["cells"]):
            errors.append("queue_order")
    if (
        type(view) is not dict
        or view.keys() != {"v", "blocks"}
        or not _matches(1, view["v"])
        or type(view["blocks"]) is not list
        or len(view["blocks"]) != 1
    ):
        return [*errors, "view_mismatch"]
    got = view["blocks"][0]
    if (
        type(got) is not dict
        or got.keys() != want.keys()
        or got["type"] != want["type"]
        or not valid_label(got["title"], 48)
    ):
        return [*errors, "block_mismatch"]

    if want["type"] == "graph":
        for key in ("nodes", "edges", "start", "steps"):
            if not _matches(want[key], got[key]):
                errors.append(f"graph_{key}")
        return errors

    frames = got["frames"]
    if type(frames) is not list or len(frames) != len(want["frames"]):
        return [*errors, "frame_count"]
    for i, (reference, frame) in enumerate(zip(want["frames"], frames, strict=True)):
        if (
            type(frame) is not dict
            or frame.keys() != reference.keys()
            or not valid_label(frame["caption"], 80)
        ):
            errors.append(f"frame_{i}_shape")
            continue
        for key in ("cells", "active"):
            if not _matches(reference[key], frame[key]):
                errors.append(f"frame_{i}_{key}")
    return errors
