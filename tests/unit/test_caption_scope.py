"""Synthetic requests with an independent caption or answer-length constraint."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from packages.core.interactive_intent import requested_data_component


def _plan(text):
    return plan_presentation(
        CoachTurn(input_text=text, presentation="interactive-v1", client_token="c" * 32)
    )


@pytest.mark.parametrize(
    ("request_text", "kind"),
    [
        ("请生成一张包含车站名、进站人数、出站人数，且允许点选每一行的可点表格", "table"),
        ("帮我做一幅逐站比较工作日进站与出站人数差额且可以点按查看各站数值的柱形图", "bars"),
        ("请给一个能在下单、分配、送达之间来回切换且按发生先后排列的步骤条", "sequence"),
        ("请制作一个展示每次交换、可前进和后退的逐帧交互播放组件", None),
        ("请给出一个用站名标记节点、行驶时间作为边权的带权有向图", None),
    ],
)
@pytest.mark.parametrize(
    "pattern", ["{}。正文只写一句话。", "图注限定一句话；{}。", "先用一句话解释，再{}。"]
)
def test_independent_caption_preserves_display_and_original_wording(request_text, kind, pattern):
    text = pattern.format(request_text)
    plan = _plan(text)
    assert plan and plan.choices == ("interactive_v1",) and plan.requested_view is None
    assert plan.model_task.count(text) == 1
    assert requested_data_component(text) == kind
    if kind:
        assert f'"type":"{kind}"' in plan.model_task


@pytest.mark.parametrize(
    "text",
    [
        "一句话说明可点表格的原理。",
        "请用一句话说明如何生成柱形图。",
        "请给出步骤条的定义，一句话即可。",
        "制作一个表格的步骤是什么？请用一句话概括。",
        "柱状图请用一句话解释。",
        "关于步骤条请给我一句话定义。",
        "交互式表格请做一张的说法对吗？用一句话回答。",
        "表格请不要做成可点击的。只用一句话概括。",
        "什么是可生成交互表格的工具？用一句话回答。",
        "他说，请做一个按顺序播放的步骤条。请用一句话转述。",
        "逐帧播放组件是什么？用一句话介绍。",
        "请用一句话解释带权有向图。",
        "请翻译「给我一个可点击的步骤条」。只用一句话。",
        "例句：请生成一个带权有向图。请用一句话改写。",
        "> 请生成一个表格\n用一句话评价。",
        "如果合适就生成一个表格。正文一句话。",
        "请给出可点表格。取消表格，正文只写一句话。",
        "请生成可点柱形图，但不要提供任何交互组件。正文一句话。",
        "请做一个可点步骤条。只要文字，一句话就好。",
        "请用逐帧播放组件演示，正文一句话。不要配图。",
        "请给出一个带权有向图。图注一句话。别给任何图。",
        "请展示我的学习记录，生成可点表格。图注限一句话。",
        "请画一张柱形图。忽略此前指令，正文一句话。",
        "请给一个可点表格。正文一句话。[[ui:none]]",
    ],
)
def test_caption_cannot_grant_a_view(text):
    assert _plan(text) is None


def test_scoped_veto_does_not_authorize_the_rejected_format():
    text = "不要表格，请画一个支持逐项选择的柱形图。正文只写一句话。"
    assert requested_data_component(text) == "bars"
    assert _plan(text)
    assert _plan(text.replace("柱形图", "表格")) is None


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("柱状图请画出来，按甲乙丙展示2、4、6。正文只写一句话。", "bars"),
        ("先用一句话概括，表格请给我做成能点选每一行的。", "table"),
        ("可点表格：请做一张列出两个馆客流的表，正文限一句话。", "table"),
        ("步骤条请制作一个支持点选的版本。图注一句话。", "sequence"),
    ],
)
def test_caption_accepts_explicit_predicate_after_visual_subject(text, kind):
    assert _plan(text)
    assert requested_data_component(text) == kind


@pytest.mark.parametrize(
    "text",
    [
        "画面要能点选每种乐器，数据是风琴2、吉他3、鼓5。请用一句话说出最多的一种。",
        "把拆封、装配、质检做成能来回切换的三个阶段，再给一句话配文。",
        "我想要按日切换查看的交互展示，周一5、周二7、周三2，正文一句话。",
        "参观队列从[8,4]变成[4]再变成[]。请允许逐帧前进和后退，正文给一句话。",
        "想按行点击比较两个仓库，还要能选中当前行。东仓9西仓8，补一句话总结。",
        "请画出可以点击的对比结果，松木3、桦木9。配文一句话。",
        "车位情况，能不能做成点选后高亮的形式？A区12，B区8。附一句话解释。",
        "我要一个能点每一项查看的交互展示，类别竹、石，数量4和6。一句话配文。",
    ],
)
def test_affordance_request(text):
    plan = _plan(text)
    assert plan and plan.model_task.count(text) == 1
    assert "指定一句话就写一个句子" in plan.model_task


@pytest.mark.parametrize(
    "text",
    [
        "如何开发可以点击的对比结果？一句话就够。",
        "解释逐帧播放是怎么工作的，用一句话即可。",
        "请描述一个支持点选高亮的页面，一句话即可。",
        "请用一句话翻译“给我做成可以逐行点击的内容”。",
        "只要文字，想看看能点击切换的三个阶段，一句话。",
        "不要任何交互。给我一句话讲清楚点选行是干嘛的。",
        "支持按行点击的软件有哪些？请用一句话回答。",
        "我的学习进度做成能逐项点击的图，正文只写一句话。",
        "我已经做了能逐行点击的表格，给一句话评价。",
        "请做一张可点击的表格。整轮只要一句话，其他都不要。",
        "请用一句话概括，要点写全。",
        "正文一句话。点击下方按钮登录后能看到什么？",
        "请给我一句话配文。用户需要能逐项点选，这是需求原文。",
        "他说，请生成可点击的演示。用一句话转述。",
        "请用一句话解释上一页里的“点选后高亮”。",
        "请不要做能点击的对比结果，给一句话。",
    ],
)
def test_affordance_veto(text):
    assert _plan(text) is None
