"""Synthetic controls for prose diagnostics and the final queue answer."""

import pytest

from packages.core.interactive import normalize_view
from scripts.coach_interactive_checks import content_errors
from scripts.coach_interactive_trace_eval import content_errors as trace_errors
from scripts.coach_interactive_trace_eval import grade


@pytest.mark.parametrize(
    ("case", "answer", "errors"),
    [
        ("i03", "不是返回下标3，而是返回下标5。", ["binary_result"]),
        ("i03", "返回下标5是不对的，正确返回下标3。", []),
        ("i03", "返回下标不是5，而是3。", []),
        ("i03", "返回下标不是3，而是5。", ["binary_result"]),
        ("i03", "不是返回下标3，而是5。", ["binary_result"]),
        ("i03", "返回下标5，你觉得对吗？", []),
        ("i03", "返回下标3.5。", ["binary_result"]),
        ("i03", "返回下标三十。", ["binary_result"]),
        ("i03", "返回下标三。", []),
        ("i03", "第1步，mid=2.5。", ["binary_midpoint"]),
        ("i03", "如果找不到，返回-1。本例返回下标3。", []),
        ("i03", "找不到时返回-1，本例返回下标5。", ["binary_result"]),
        ("i04", "最长长度为4.9。", ["window_length"]),
        ("i04", "最长长度不是4，而是4.5。", ["window_length"]),
        ("i04", "当前长度为2，最终最长长度为6。", ["window_length"]),
        ("i04", "最长长度为4字节。", ["window_length"]),
        ("i04", "最长长度为４个字符。", []),
        ("i04", "最长长度为4.0。", []),
        ("i04", "最长长度为6是错误的，最终最长长度为4。", []),
    ],
)
def test_numeric_claim_scope(case, answer, errors):
    assert content_errors(case, answer) == errors


def test_trace_negation_is_local():
    assert trace_errors("t01", "第三轮不是4不动，而是6不动。") == ["insertion_shift_contradiction"]
    assert trace_errors("t01", "第三轮，6不动是不对的，6要右移。") == []
    assert trace_errors("t02", "不是只高亮一项，而是每帧只显示一个值。") == ["xor_single_item"]


@pytest.mark.parametrize(
    ("answer", "valid"),
    [
        ("8,2", True),
        ("[８，２]。", True),
        ("8 → 2", True),
        ("8 2", True),
        ("`[8, 2]`。", True),
        ("**8 → 2**", True),
        ("8.2。", False),
        ("8.2", False),
        ("不是8和2", False),
        ("8秒和2秒", False),
        ("8,2 不正确", False),
        ("[8,2", False),
        ("-8,2", False),
        ("8,3", False),
    ],
)
def test_queue_requires_complete_order(answer, valid):
    block = {
        "type": "trace",
        "title": "队列",
        "frames": [
            {"caption": "初始", "cells": [2, 8], "active": 0},
            {"caption": "结束", "cells": [8, 2], "active": 1},
        ],
    }
    view = {"v": 1, "blocks": [block]}
    assert normalize_view(view) == view
    sample = {"id": "t04", "expected": view}
    assert grade(sample, answer, view) == ([] if valid else ["queue_order"])
