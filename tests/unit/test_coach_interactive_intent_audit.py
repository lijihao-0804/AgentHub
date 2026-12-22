"""Question-only regressions for the dynamic teaching renderer."""

import pytest

from packages.core.interactive_intent import custom_requested, intended_problem, matches_input


def animation(pid):
    return {"type": "animation", "problem_id": pid}


def example(kind, **fields):
    return {"type": "example", "kind": kind, **fields}


@pytest.mark.parametrize(
    "text",
    [
        "不用原题动画，请用我给的数组 [3,2,1] 动态演示排序",
        "不要默认动画，改用小顶堆演示",
        "不需要原题动画，给我动态推演",
        "请用不同的数据演示最大栈",
        "用我给的例子演示",
        "LRU 缓存容量为二，依次访问 A B A C",
        "请把移动零改为覆盖法",
        "换一种算法演示",
        "请用归并排序演示",
        "把参数改成 4",
        "先不要原题动画，用表格展示 [1,2]",
        "第70题 n=8",
        "滑动窗口最大值，k=3",
        "请用另一种解法演示",
        "换个例子讲解最大栈",
        "先用 k=4 演示第215题原题动画，另加表格",
        "请用自己的数组 [1,2] 先放原题动画，再附表格",
        "第215题，求第4大",
        "第215题，用堆排",
        "用另外的数据做动画",
        "请换一套数据演示",
    ],
)
def test_no_preset_substitution(text):
    assert custom_requested(text)
    assert not matches_input(text, animation(146))
    assert not matches_input(text, example("array"))
    assert matches_input(text, {"type": "trace"})


@pytest.mark.parametrize(
    "text,old,new",
    [
        ("从最大栈换成最小栈", 716, 155),
        ("LRU切换到LFU", 146, 460),
        ("请把两数之和改成三数之和的动画", 1, 15),
        ("从移动零切到二分查找", 283, 704),
    ],
)
def test_destination_wins(text, old, new):
    assert intended_problem(text) == new
    assert not custom_requested(text)
    assert not matches_input(text, animation(old))
    if new != 704:
        assert matches_input(text, animation(new))


@pytest.mark.parametrize(
    "text",
    [
        "二分查找 3 次就够了吗",
        "用3步演示移动零",
        "用 3 题演示",
        "找146题的原题动画",
        "第3题，my_s=abba",
        "my_target=5",
        "v2target=5",
        "x.capacity=4",
        "数组下标[2]表示什么",
        "用滑动窗口演示第3题",
        "用 LC 3 演示",
        "用 3 步演示滑窗",
        "用3步演示无重复字符的最长子串",
        "用 3 个例子演示滑窗",
        "用双指针演示滑窗",
        "用编号 3 的题目演示滑窗",
        "token=7",
        "my_k=3",
        "第3题，换成默认动画",
        "从无重复字符的最长子串换成移动零",
    ],
)
def test_not_input(text):
    assert not custom_requested(text)


def test_user_values_and_kind_must_agree():
    data = [0, 1, 2]
    array = example("array", input=data)
    binary = example("binary_search", input=data, target=1)
    for text in ("演示移动零 [0,1,2]", "用数组 0，1，2 演示移零"):
        assert matches_input(text, array)
        assert not matches_input(text, binary)
        assert not matches_input(text, example("array", input=[0, 1]))
    assert not matches_input("演示二分查找", animation(146))
    assert not matches_input("演示最大栈", example("array"))
    assert matches_input("二分查找 [0,1,2]，my_target=2", binary)
    assert not matches_input("二分查找 [0,1,2]，目标是 2", binary)
    assert not matches_input("移动零用 [0,1,2]，改为覆盖法", array)
    assert not matches_input("在[1,2]和[3,4]中选一个", array)
    assert not matches_input("用数组 [1,2]，目标是 1", example("array", input=[1, 2]))


def test_replacement_values():
    text = "二分查找，把 [1,2] 换成 [3,4]，目标从 1 改为 4"
    assert not matches_input(text, example("binary_search", input=[1, 2], target=1))
    assert matches_input(text, example("binary_search", input=[3, 4], target=4))
    text = "滑窗，字符串改成猫a猫"
    assert not matches_input(text, example("sliding_window", input="abc"))
    assert matches_input(text, example("sliding_window", input="猫a猫"))


@pytest.mark.parametrize(
    "text,value",
    [
        ("用 aBba 演示", "aBba"),
        ("第3题，换成猫a猫", "猫a猫"),
        ("滑窗，把“abc”换成“猫猫”", "猫猫"),
        ("滑窗，用 123 演示", "123"),
        ("第3题用 s=abba 演示", "abba"),
    ],
)
def test_string_value_not_previous_example(text, value):
    assert not matches_input(text, example("sliding_window", input="abc"))
    assert matches_input(text, example("sliding_window", input=value))


def test_question_with_algorithm_and_negative_numbers():
    text = "请用二分查找在 [−3,1,4] 中找 −3"
    assert matches_input(text, example("binary_search", input=[-3, 1, 4], target=-3))
    assert not matches_input(text, example("binary_search", input=[3, 4], target=3))
    assert not matches_input(text, example("array", input=[-3, 1, 4]))


@pytest.mark.parametrize(
    "text",
    ["#215 指定 k=4", "第215题，K 为 4", "#215 用堆排序演示", "#215 堆排序动画"],
)
def test_quickselect_is_not_the_requested_player(text):
    assert not matches_input(text, animation(215))
    assert matches_input(text, {"type": "trace"})


@pytest.mark.parametrize("text", ["#146 LFU 缓存", "第146题演示 LFU", "LC146 和 LFU"])
def test_number_must_not_hide_conflicting_cache_name(text):
    assert not matches_input(text, animation(146))
    assert not matches_input(text, example("lru_cache"))
    assert matches_input("#146 LRU 缓存", animation(146))
    assert matches_input("#460 同频时按 LRU 淘汰", animation(460))
