"""Independent synthetic development turns. Send only body plus a fresh client token."""

import re
import unicodedata

_CONTROL = re.compile(r"\[\s*\[\s*(?:ui|view)\s*:", re.IGNORECASE)


def cases() -> list[dict]:
    """Build fresh requests and exact GET projections, without any shared mutable fixtures."""
    rows = []
    for key, text, problem, block in (
        (
            "i01",
            "请用第146题的原题动画演示，刚访问过的键为什么能留下来？",
            146,
            {"type": "animation", "problem_id": 146},
        ),
        (
            "i02",
            "用第716题最大栈的原题动画演示一下，删除最大值时栈怎么变？",
            716,
            {"type": "animation", "problem_id": 716},
        ),
        (
            "i03",
            "请用二分查找逐步演示在 [-9, -5, -5, -2, 0, 7] 里找 -2，范围怎么缩小？",
            None,
            {
                "type": "example",
                "kind": "binary_search",
                "input": [-9, -5, -5, -2, 0, 7],
                "target": -2,
            },
        ),
        (
            "i04",
            "用字符串“猫a2猫b2”演示无重复字符的最长子串，滑动窗口怎么移动？",
            None,
            {"type": "example", "kind": "sliding_window", "input": "猫a2猫b2"},
        ),
        (
            "i05",
            "用 [0, -3, 0, 0, 1, -3] 动态演示移零，非零元素怎么保持原来的顺序？",
            None,
            {"type": "example", "kind": "array", "input": [0, -3, 0, 0, 1, -3]},
        ),
        (
            "i06",
            "不要图解，也不要动画，只用文字解释为什么广度优先搜索能找到无权图的最短路径。",
            None,
            None,
        ),
    ):
        body = {"presentation": "interactive-v1", "input_text": text, "study_mode": "auto"}
        if problem is not None:
            body["page_context"] = {"problem_id": problem}
        if key == "i02":
            body.update(study_mode="hint", teaching_step="demo")
        expected = None if block is None else {"v": 1, "blocks": [block]}
        rows.append({"id": key, "body": body, "expected": expected})
    return rows


def _matches(expected: object, actual: object) -> bool:
    # Ordinary equality accepts True and 1.0 as the integer 1, including inside arrays.
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(
            _matches(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return len(expected) == len(actual) and all(
            _matches(value, actual[i]) for i, value in enumerate(expected)
        )
    return expected == actual


def grade(sample: dict, answer: str, view: dict | None) -> list[str]:
    """Check the final reply and projection without returning any supplied content."""
    errors = []
    if not _matches(sample["expected"], view):
        errors.append("view_mismatch")
    text = unicodedata.normalize("NFKC", answer) if type(answer) is str else ""
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    if not any(c.isprintable() and not c.isspace() for c in text):
        errors.append("missing_reply")
    if _CONTROL.search(text):
        errors.append("control_leak")
    return errors
