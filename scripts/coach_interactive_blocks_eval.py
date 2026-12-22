"""Synthetic interactive-v1 development turns. Send only body and a fresh token.

Grade the projected data and block order after protocol validation. Titles and
reply quality are outside this score. Keep expected projections evaluator-side.
"""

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


def grade(sample: dict, answer: str, view: dict | None) -> list[str]:
    """Compare ordered data with exact JSON types, ignoring only title wording."""
    expected = sample["expected"]
    if type(view) is not dict or type(view.get("blocks")) is not list:
        return ["view_mismatch"]
    blocks = view["blocks"]
    if len(blocks) != len(expected["blocks"]):
        return ["block_count"]
    errors = []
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
