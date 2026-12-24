"""Synthetic format requests, independent of the exercise catalog."""

import pytest

from packages.core.animation_catalog import ANIMATIONS
from packages.core.interactive_intent import (
    intended_problem,
    matches_input,
    private_data_request,
    requested_data_component,
    switched_problem,
)


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("用表格对比两种工艺，再用一句话说明。", "table"),
        ("请把各批次的结果整理成一份可排序的对照表。", "table"),
        ("不要只用文字，请画出条形图。", "bars"),
        ("别只给我文字，给我一张柱状图。", "bars"),
        ("表格不用，改用步骤条展示。", "sequence"),
        ("不要柱图，请改用对比表。", "table"),
        ("请用步骤导航，不要默认高亮。", "sequence"),
        ("请分别展示各地销量的柱图。", "bars"),
        ("先解释‘画出柱图’这句话，再给出表格。", "table"),
        ("以步骤序列展示‘拆开’和‘装回’。", "sequence"),
        ("请用表格展示甲、乙两组，表格保留两位小数。", "table"),
        ("用表格解释两种方法的区别。", "table"),
        ("三个人依次进场，请生成步骤条。", "sequence"),
        ("别只给文字，用柱图展示若干样本。", "bars"),
        ("> 请画柱图\n请用表格展示数据。", "table"),
    ],
)
def test_one_explicit_format(message, kind):
    assert requested_data_component(message) == kind


@pytest.mark.parametrize(
    "message",
    [
        "请给出步骤条，算了，取消吧。",
        "请生成表格。更正，只用文字。",
        "请画柱图，图就不用了。",
        "请给出步骤序列，最后还是不要了。",
        "请生成表格，表格不需要了。",
        "请生成表格。改成文字说明。",
        "请给出步骤条，组件就别加了。",
        "若有数据才给出表格。",
        "我正在制作步骤条。",
        "请解释表格是什么。",
        "请给出表格还是不要了。",
        "不希望你输出表格。",
        "并不是要你画柱图。",
        "请给出表格、柱状图和步骤条。",
        "请输出步骤条，或者表格也行。",
        "如果有异常，请展示表格，否则给出说明。",
        "只有数据齐全才画柱图。",
        "请用一句话解释步骤条。",
        "请展示如何制作表格。",
        "请给出制作柱图的方法。",
        "请给出步骤序列和步骤条的区别。",
        "使用表格有什么好处？",
        "上次我让你给出表格，现在只讨论措辞。",
        "需求写着：请输出步骤序列。这样写清楚吗？",
        "> 请给出表格\n这句要求明确吗？",
        "请翻译 '请画柱图'。",
        "原文是‘请用表格列出结果’。",
        "他说「标题为“例子”，请画柱图」。",
        "原文：“请生成步骤条",
        "请根据‘我的笔记’制作表格。",
        "请画柱图，数据来自我的学习记录。",
        "请用表格展示个人资料。",
        "请把附件做成步骤条。",
        pytest.param("请给出步骤条。" + "甲" * 12_000, id="over-turn-budget"),
        "请给出表格。\n```data\n1\n```",
    ],
)
def test_ambiguous_declined_reported_or_private(message):
    assert requested_data_component(message) is None


@pytest.mark.parametrize("length", [2400, 2401, 12_000])
@pytest.mark.parametrize("pad", [" ", "甲"])
def test_padding_does_not_change_format_or_hide_late_veto(length, pad):
    request = "请用表格列出三个人的速度。"
    text = request.rjust(length, pad)
    assert not private_data_request(text)
    assert requested_data_component(text) == "table"
    for veto in ("只用文字。", "我的笔记"):
        assert requested_data_component(request.ljust(length - len(veto), pad) + veto) is None


@pytest.mark.parametrize(
    "message",
    [
        "请用表格列出我最近一周的错题和提交时间",
        "请画柱图展示我过去一个月的通过率。",
        "请给出表格，内容来自「我 的 练习记录」。",
        "请生成步骤条，使用本\u200b人的笔记。",
        "请展示复习队列的步骤条。",
    ],
)
def test_personal_source_veto(message):
    assert private_data_request(message)
    assert requested_data_component(message) is None


@pytest.mark.parametrize(
    ("text", "target"),
    [
        ("从第20题切换到移动零，演示一下", 283),
        ("从＃１４６换到最小栈。", 155),
        ("从 LC 20 切到 二分查找", 704),
        ("从最大栈改为最小栈", 155),
        ("切换到 lFu，演示一下", 460),
    ],
)
def test_explicit_destination_supersedes_source(text, target):
    assert switched_problem(text) == intended_problem(text) == target
    assert not matches_input(text, {"type": "animation", "problem_id": 20})


def test_catalog_titles_are_opaque_to_negation():
    for pid, title in ANIMATIONS.items():
        assert switched_problem(f"从第20题切换到{title}，演示一下") == pid


def test_source_alias_does_not_conflict_with_new_policy():
    text = "从第146题 LRU 切换到 LFU，演示一下"
    assert matches_input(text, {"type": "animation", "problem_id": 460})
    assert not matches_input(text, {"type": "animation", "problem_id": 146})


@pytest.mark.parametrize(
    "text",
    [
        "第20题不要切换到移动零",
        "第20题不切换到移动零",
        "第20题切换到移动零或最小栈",
        "从第20题切换到第283题",
        "从第20题切换到移动零，再切到最小栈",
        "从#20切换到移动零，再讲#1",
        "第20题，输入换成移动零",
        "第20题，解释‘换成移动零’",
        "第20题，改用[1,2,3]",
        "比较第20题与移动零",
    ],
)
def test_no_named_override(text):
    assert switched_problem(text) is None
    assert intended_problem(text) is None
