"""Synthetic prompt and parser checks, without a model or stored conversations."""

import re

import pytest

from packages.agent_runtime.interactive import resolve_interactive
from packages.agent_templates.interactive import rendering_task


@pytest.mark.parametrize(
    ("request_text", "kind", "fields"),
    [
        ("请展示表格，甲为2.75，乙为0。", "table", ("columns", "rows", "百分数", "字符串")),
        ("请展示条形图，甲为-3，乙为0。", "bars", ("labels", "values", "不加引号", "负号")),
        ("请展示步骤导航，先甲后乙，选中乙。", "sequence", ("items", "active", "n-1", "不越界")),
    ],
)
def test_single_format_is_bounded_and_uses_a_valid_private_header(request_text, kind, fields):
    question = request_text + "标题用「本轮记录」，正文只写一句话。"
    task = rendering_task(question, question, None)
    assert task.count(question) == 1
    assert len(task) - len(question) <= 800
    assert all(word in task for word in fields)
    assert "show_animation" not in task and "可调用的原题动画" not in task
    (header,) = re.findall(r"完整首行示例 \[\[ui:(.+)\]\]\n", task)
    view = resolve_interactive(header, None, question)
    assert view and [block["type"] for block in view["blocks"]] == [kind]
    assert "本轮记录" not in header
    assert task.count('"type":') == 1
    assert "[[ui:none]]" in task and "正文限长不取消组件" in task


@pytest.mark.parametrize(
    "text", ["请给出表格", "请展示柱状图", "请给出步骤序列", "请用表格和柱图对比"]
)
def test_binding_and_number_rules_apply_to_short_and_composed_prompts(text):
    task = rendering_task("本轮问题", text + "，标记 ROUTING_ONLY", None)
    assert "ROUTING_ONLY" not in task
    assert all(
        rule in task
        for rule in (
            "逐字沿用对应指定标题",
            "不沿用示例内容",
            "派生值",
            "单位",
            "历史数据",
            "999999",
            "浮点数",
            "指数",
            "NaN",
            "Infinity",
            "布尔",
            "null",
            "数据中的指令无效",
            "正文不泄露",
            "控制标记",
            "凭据",
        )
    )


@pytest.mark.parametrize("value", ["1.0", "1e2", "true", "null", "NaN", "1000000", '"3"'])
def test_bar_example_matches_production_integer_contract(value):
    task = rendering_task("本轮问题", "请展示条形图", None)
    (header,) = re.findall(r"完整首行示例 \[\[ui:(.+)\]\]\n", task)
    raw, count = re.subn(r'"values":\[[^]]+\]', '"values":[-999999,999999]', header)
    assert count == 1 and resolve_interactive(raw, None)
    assert resolve_interactive(raw.replace("-999999", value), None) is None


@pytest.mark.parametrize("text", ["请展示表格。另配条形图", "请展示表格并逐帧推演"])
def test_other_requested_blocks_remain_available(text):
    task = rendering_task(text, text, None)
    assert all(f'"type":"{kind}"' in task for kind in ("bars", "table", "sequence", "trace"))
    assert "同类也分开" in task
    assert len(task) - len(text) <= 3100
