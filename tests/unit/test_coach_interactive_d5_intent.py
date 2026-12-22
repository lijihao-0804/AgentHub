"""Public player selection and literal substitution checks."""

import pytest

from packages.core.animation_catalog import ANIMATIONS
from packages.core.interactive_intent import custom_requested, intended_problem, matches_input


def animation(pid):
    return {"type": "animation", "problem_id": pid}


def example(kind, data, **kwargs):
    return {"type": "example", "kind": kind, "input": data, **kwargs}


def test_exact_catalog_names_are_not_custom_data():
    for pid, name in ANIMATIONS.items():
        for text in (f"请播放{name}的原题动画", f"换成{name}", f"用{name}演示"):
            assert intended_problem(text) == pid, text
            assert not custom_requested(text), text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("请播放最大栈原题动画", 716),
        ("请演示 lRu", 146),
        ("ＬＦＵ怎么淘汰？", 460),
        ("最短单词距离Ⅲ", 245),
        ("反转链表 II", None),
        ("最大数组长度是多少", None),
        ("子集和问题", None),
        ("preLRUCache", None),
        ("LRU和LFU分别演示", None),
        ("比较最小栈与最大栈", None),
        ("从最大栈切换到 #146", None),
        ("第912题的归并排序", None),
        ("这一步为什么移到这里？", None),
    ],
)
def test_only_unambiguous_names(text, expected):
    assert intended_problem(text) == expected


def test_fixed_player_cannot_replace_named_exercise_or_custom_operations():
    assert matches_input("请播放最大栈原题动画", animation(716))
    assert not matches_input("请播放最大栈原题动画", animation(146))
    for text, number in [
        ("#146 容量=2，按 A B A C 演示", 146),
        ("#716 依次压入3、4、3后执行popMax", 716),
        ("第347题请用小顶堆演示", 347),
        ("演示移动零，改用覆盖", 283),
    ]:
        assert custom_requested(text)
        assert not matches_input(text, animation(number))
        assert matches_input(text, {"type": "trace"})


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("第3题，请用 abba 演示滑动窗口", "abba"),
        ("用 abba 演示", "abba"),
        ("用“AbBa”演示", "AbBa"),
        ("滑窗，字符串是 AbB9", "AbB9"),
        ("用字符串“猫a2猫b2”演示无重复字符的最长子串", "猫a2猫b2"),
        ("请用猫a猫演示滑窗", "猫a猫"),
        ("第3题，输入「」", ""),
    ],
)
def test_exact_string_and_no_fallback(text, value):
    assert not matches_input(text, animation(3))
    assert not matches_input(text, {"type": "example", "kind": "sliding_window"})
    assert matches_input(text, example("sliding_window", value))
    assert not matches_input(text, example("sliding_window", "abc"))


def test_explicit_array_and_binary_target():
    text = "#283 用 [0，2] 演示移动零"
    assert matches_input(text, example("array", [0, 2]))
    assert not matches_input(text, example("array", [9, 0]))
    assert not matches_input(text, animation(283))
    text = "请用二分查找逐步演示在 [-9, -5, -5, -2, 0, 7] 里找 -2"
    data = [-9, -5, -5, -2, 0, 7]
    assert matches_input(text, example("binary_search", data, target=-2))
    assert not matches_input(text, example("binary_search", data, target=2))
    assert not matches_input(text, example("binary_search", data[1:], target=-2))
    assert not matches_input("二分查找 []，target=5", example("binary_search", [5], target=5))
    assert not matches_input("目标值为 -1", example("binary_search", [], target=0))


def test_no_spurious_binding_on_followup_or_separate_chart():
    assert matches_input("这里为什么只移动R？", example("array", [0, 1]))
    assert matches_input("刚才区间是[0,2]，为什么？", example("binary_search", [1, 2, 3], target=2))
    assert not custom_requested("请用第3题演示")
    assert matches_input("从[1,2]和[3,4]中选一个", example("array", [3, 4]))
    assert matches_input("换成第716题", animation(716))
    assert matches_input("请换成原题动画", animation(716))
    assert matches_input("请先展示第146题原题动画，再用表格列出[0,1]", animation(146))
