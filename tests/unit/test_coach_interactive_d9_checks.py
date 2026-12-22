"""Synthetic positive and negative controls. No live model or IF dependency."""

import pytest

from scripts.coach_interactive_checks import content_errors


@pytest.mark.parametrize(
    ("key", "answer"),
    [
        ("i01", "命中后把节点提到表头，想想接下来谁先被淘汰。"),
        ("i01", "字典负责定位，双向链表记录先后。"),
        ("i02", "最大堆和双向链表分别对应什么顺序？"),
        ("i02", "不是辅助栈。相同值按插入序号取最新节点。"),
        ("i03", "第1步 mid=2，第2步 mid=4，第3步 mid=3。返回下标 3。"),
        ("i03", "先看闭区间的中点，要丢掉哪一半？"),
        ("i04", "最长无重复子串长度为 4，对应子串 a2猫b。"),
        ("i04", "旧位置在窗口外时 L 不回退。当前长度为 3。"),
        ("i05", "读指针遇非零就和写指针互换，不是覆盖后补零。"),
        ("i05", "W<R 且 R 处为非零时，a[W] 一定是 0。结果 [-3, 1, -3, 0, 0, 0]。"),
        ("i06", "队列先进先出，同一层顶点先被处理。"),
    ],
)
def test_alternate_wording_and_partial_hints(key, answer):
    assert content_errors(key, answer) == []


@pytest.mark.parametrize(
    ("key", "answer", "label"),
    [
        ("i01", "只看数组排序。", "lru_missing_signal"),
        ("i01", "get(1)、put(3)。此时链表中 1 紧邻表头。", "lru_front_after_insert"),
        ("i02", "维护辅助栈和前缀最大值。", "max_stack_other_scheme"),
        ("i02", "从左到右扫描一遍。", "max_stack_missing_signal"),
        ("i03", "第 2 步：mid = 3。", "binary_midpoint"),
        ("i03", "如果向上取整，依次访问下标 2、4、3。", "binary_ceil_path"),
        ("i03", "最后返回下标 -1。", "binary_result"),
        ("i04", "最长长度为 3。", "window_length"),
        ("i04", "对应的子串是 猫b2。", "window_substring"),
        ("i04", "窗口会退回，导致结果偏小。", "window_retreat_direction"),
        ("i05", "按顺序写入，最后统一补 0。", "zeros_overwrite"),
        ("i05", "结果 [-3,-3,1,0,0,0]。", "zeros_result"),
        ("i05", "这里只交换三次（W=0 时与自身交换不算），不是覆盖后补零。", "zeros_self_swap"),
        ("i05", "当 R 处为非零时，a[W] 必定是 0。", "zeros_missing_distinct_pointers"),
    ],
)
def test_explicit_contradictions_and_missing_signals(key, answer, label):
    errors = content_errors(key, answer + answer)
    assert label in errors
    assert len(errors) == len(set(errors))


def test_invalid_inputs():
    assert content_errors("bad", "文本") == ["unknown_case"]
    assert content_errors("i01", "  ") == ["missing_reply"]


def test_intermediate_states_and_negated_alternatives():
    assert content_errors("i02", "最大堆配合双链表，无需辅助栈。") == []
    assert content_errors("i03", "找不到时返回 -1。本例返回下标 3。") == []
    assert content_errors("i04", "当前最长长度为 3。最终最长长度为 4。") == []
    assert content_errors("i05", "交换后得到 [-3,0,0,0,1,-3]。无需在最后补零。") == []
