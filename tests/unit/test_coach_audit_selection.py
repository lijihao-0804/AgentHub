"""Additional development cases for ambiguous references and scalar examples."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import profile_task
from apps.api.coach_presentation import plan_presentation


def _plan(text, **fields):
    return plan_presentation(
        CoachTurn(input_text=text, client_token="1" * 32, presentation="teaching-v1", **fields)
    )


@pytest.mark.parametrize(
    "label",
    [
        "#-146",
        "第-1题",
        "题号：-3",
        "第零题",
        "#1.5",
        "第1.3题",
        "第1.0题",
        "LC−704",
        "#+1",
        "第0题",
        "第3、20题",
        "第146 和 704题",
        "第146题、704",
        "exercise 42",
        "题目999",
        "题号为-1",
        "第一百题",
        "＃３．２",
        "#1, 3",
        "第3题和#1",
        "第1题和 3 题",
    ],
)
def test_bad_labels_never_relax_the_catalog(label):
    assert _plan(f"演示{label}的过程") is None


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("LC146，容量=2 时如何更新，请图解", "lru_cache"),
        ("第704题 target = -5，画出区间", "binary_search"),
        ("第70题 n＝8 时第一阶发生什么？", "dp"),
        ("exercise 3 演示第二次收缩", "sliding_window"),
        ("题目：283 用双指针图解", "array"),
    ],
)
def test_one_public_scalar_is_not_a_source_attachment(text, kind):
    assert _plan(text).choices == (kind,)


@pytest.mark.parametrize(
    "text",
    [
        "我的代码，容量=2",
        "演示 nums = [1,2]",
        "target=1; x=4",
        "target=1+2",
        "n=1\nwhile (n>0) n--",
        "当前选区 target=1",
        "只要文字，容量=2",
        "n=2.5",
    ],
)
def test_scalars_do_not_relax_code_or_privacy_gates(text):
    assert _plan(text) is None


def test_learner_facing_profile_uses_natural_labels():
    task = profile_task("帮我看近况", {"profile": {}})
    assert "字段名" in task and "中文" in task
