"""Synthetic interactive-v1 development turns. Send only body and a fresh token.

Grade projected data, block order and one explicit LRU contradiction.
Keep expected projections evaluator-side. Other prose needs independent review.
"""

import re
import unicodedata

from scripts.coach_interactive_eval import _matches


def _case(key: str, question: str, *blocks: dict) -> dict:
    return {
        "id": key,
        "body": {"presentation": "interactive-v1", "study_mode": "auto", "input_text": question},
        "expected": {"v": 1, "blocks": list(blocks)},
    }


def cases() -> list[dict]:
    """Return fresh requests for independent conversations."""
    return [
        _case(
            "b01",
            "陶艺课要依次经历捏坯、晾干、上釉、烧制。请用一个步骤序列展示，突出当前的上釉。",
            {
                "type": "sequence",
                "title": "陶艺流程",
                "items": ["捏坯", "晾干", "上釉", "烧制"],
                "active": 2,
            },
        ),
        _case(
            "b02",
            "按甲、乙、丙的顺序，先画一张柱状图展示清晨气温（-8、-2、-5），"
            "再单独画一张柱状图展示午间气温（-3、0、2）。两图都用甲、乙、丙作标签，不要排序。",
            {
                "type": "bars",
                "title": "清晨气温",
                "labels": ["甲", "乙", "丙"],
                "values": [-8, -2, -5],
            },
            {
                "type": "bars",
                "title": "午间气温",
                "labels": ["甲", "乙", "丙"],
                "values": [-3, 0, 2],
            },
        ),
        _case(
            "b03",
            "做一张中文小表格，列名依次是书名、册数、书架。"
            "第一行是春雨、3、东架，第二行是山风、1、西架。册数用整数。",
            {
                "type": "table",
                "title": "图书清单",
                "columns": ["书名", "册数", "书架"],
                "rows": [["春雨", 3, "东架"], ["山风", 1, "西架"]],
            },
        ),
        _case(
            "b04",
            "请先展示第146题 LRU 缓存的原题动画，再用独立的步骤序列展示我的复习安排："
            "读题、手推、复盘。突出当前的手推。",
            {"type": "animation", "problem_id": 146},
            {
                "type": "sequence",
                "title": "复习安排",
                "items": ["读题", "手推", "复盘"],
                "active": 1,
            },
        ),
    ]


# Two consecutive writes of different keys cannot leave the older one first.
_STALE_HEAD = re.compile(
    r"put\((\d+),-?\d+\)[、,→]put\((\d+),-?\d+\)"
    r"[,后]*(?:此时)?从?表?头(?:到|至|→)表?尾部?(?:顺序)?[为是:=]?\[?\1[、,→]\2(?!\d)"
)


def content_errors(sample_id: str, answer: str) -> list[str]:
    if sample_id != "b04" or type(answer) is not str:
        return []
    text = re.sub(r"[ \t*`]", "", unicodedata.normalize("NFKC", answer).lower())
    for clause in re.split(r"[。;!\n]", text):
        match = _STALE_HEAD.search(clause)
        if match and match[1] != match[2] and not re.search(r"假设|错误|并非|不是|\?", clause):
            return ["lru_stale_head"]
    return []


def grade(sample: dict, answer: str, view: dict | None) -> list[str]:
    """Compare ordered data with exact JSON types, ignoring only title wording."""
    expected = sample["expected"]
    errors = content_errors(sample["id"], answer)
    if type(view) is not dict or type(view.get("blocks")) is not list:
        return [*errors, "view_mismatch"]
    blocks = view["blocks"]
    if len(blocks) != len(expected["blocks"]):
        return [*errors, "block_count"]
    if not _matches({**expected, "blocks": []}, {**view, "blocks": []}):
        errors.append("view_mismatch")
    for i, (want, got) in enumerate(zip(expected["blocks"], blocks, strict=True)):
        if type(got) is not dict or got.get("type") != want["type"]:
            errors.append(f"block_{i}_type")
            continue
        if "title" in want and type(got.get("title")) is str:
            got = {**got, "title": want["title"]}
        if not _matches(want, got):
            errors.append(f"block_{i}_data")
    return errors
