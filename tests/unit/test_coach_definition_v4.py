"""Synthetic definition questions at the shared and Coach boundaries."""

import unicodedata

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import concise_reply, plan_presentation, prefer_immediate_text
from packages.core.definition_intent import is_definition_request


def turn(text, **fields):
    return CoachTurn(
        input_text=text, client_token="a" * 32, presentation="interactive-v1", **fields
    )


@pytest.mark.parametrize(
    "text",
    [
        "某部门说设备的 Q92 指标为五百。这里的 Q92 是指什么？",
        "会上说要用 RBC 同步账单。RBC 在这里指什么？",
        "同事提到，工单的 SLA 是八小时。这里的 SLA 是指什么？",
        "网页示例写着，发票的 R7B 为待定。R7B 在这里指什么？",
        "手册说：门禁卡标有 DQX。文中的 DQX 指什么？",
        "用户说，回执上有 MTD。这里的 MTD 指什么？",
        "明细里标了Ｆ６Ａ，Ｆ６Ａ指的是什么？",
        "排版规范提到了孤行控制。这里的孤行控制是什么意思？",
        "什么是写时复制？",
        "什么叫做相位延迟？",
        "请解释数据库连接池是什么？",
        "浏览器的同源策略有什么用？",
        "“滑移系”是什么？",
    ],
)
def test_single_term_request_preserves_input_and_stays_short(text):
    folded = unicodedata.normalize("NFKC", text).casefold()
    for variant in (text, folded, folded.replace(" ", "")):
        assert is_definition_request(variant)
    payload = turn(text)
    assert plan_presentation(payload) is None and prefer_immediate_text(payload)
    task = concise_reply(payload)
    assert task.count(text) == 1 and "未经核对的例子" in task
    assert "逐段" not in task and "分别展开" not in task
    assert payload.input_text == text


@pytest.mark.parametrize(
    "text",
    [
        "纸上写了 TSX。这里的 TS 是指什么？",
        "同事提到，工单的 SLA 是八小时。这里的 SLO 是指什么？",
        "同事提到，请先核对 SLA。这里的 SLA 是指什么？",
        "同事提到，先统计 SLA 再拟一个方案。SLA 在这里指什么？",
        "同事提到，SLA 是八小时，帮我写邮件。这里的 SLA 是指什么？",
        "同事说，帮忙查一下 R1。这里的 R1 是什么？",
        "什么是连接池并说明理由？",
        "什么是连接池并举两个例子？",
        "发货单提到分箱。这里的批次是什么意思？",
        "这里的入库单指什么？",
        "这是什么？",
        "请画表格。表格是什么意思？",
        "当前题目的答案是什么？",
        "计算两批货物的差值。差值是什么？",
        "三乘七的结果是什么？",
        "请严格证明数据库连接池是什么。",
        "数据库连接池是什么？还有什么用？",
        "数据库连接池是什么？请说明原因。",
        "如果写入失败，数据库事务的结果是什么？",
        "请详细解释数据库连接池是什么？",
        "执行 f(x) 的输出是什么？",
        "会上提到 ABC。手册提到 ABC。ABC 在这里指什么？",
    ],
)
def test_no_incomplete_or_compound_shortcuts(text):
    assert not is_definition_request(text)
    assert not prefer_immediate_text(turn(text))


@pytest.mark.parametrize(
    "text",
    ["请用表格解释写时复制。", "什么是最长回文子串？", "第57题的步骤是什么？"],
)
def test_keep_interactive_tasks(text):
    payload = turn(text)
    assert not prefer_immediate_text(payload)
    assert plan_presentation(payload) is not None


@pytest.mark.parametrize("page", [{"title": "印刷工艺"}, {"problem_id": 57}])
def test_page_is_still_material(page):
    payload = turn("什么是写时复制？", page_context=page)
    before = payload.evidence()
    assert not prefer_immediate_text(payload)
    assert plan_presentation(payload) is not None
    assert payload.evidence() == before and before["page_context"] == page


def test_definition_does_not_generalize_one_possible_implementation():
    assert "勿把一种实现当作通则" in concise_reply(turn("什么是写时复制？"))


def test_compound_question_does_not_end_after_the_cause():
    prompt = concise_reply(
        turn("库存更新时两个请求都先读到剩余量，为什么会超卖？并说明如何让写入原子生效。")
    )
    assert prompt and "说清原因就结束" not in prompt
