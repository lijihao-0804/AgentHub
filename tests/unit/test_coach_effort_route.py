"""General purpose prose, distinct from a request for the interactive renderer."""

import pytest

from tests.unit.test_coach_depth_v6 import _submit
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]

_SCENARIO = (
    "某研究团队每三天扫描一次湿地，生成图像列表。监测仪器偶尔断电，"
    "存储设备也可能晚到。请解释为什么无法保证每个观察点都有连续记录。"
)


@pytest.mark.parametrize(
    "tail,balanced",
    [
        ("请逐项分析可能原因。", True),
        ("请指定最少两个观测条件，分别解释。", True),
        ("请给出严格证明。", False),
        ("请深入推理这里的因果关系。", False),
    ],
)
@pytest.mark.asyncio
async def test_scenarios_do_not_need_a_renderer_or_domain_whitelist(route, tail, balanced):
    text = _SCENARIO + tail
    task = await _submit(route, text)
    assert not task["prefer_immediate_text"]
    assert task["prefer_balanced_text"] is balanced
    assert not task["presentation_choices"]
    assert task["redact_interactive"]
    assert task["model_task"].count(text) == 1
    assert "代回全部约束" in task["model_task"]


@pytest.mark.parametrize(
    "tail",
    [
        "请用折线图展示。",
        "用交互组件帮我理解。",
        "请举例并绘制时序图。",
        "请用一张表格解释。",
        "画一个能播放的演示。",
        "请给一个动画。",
        "Show a chart.",
        "Draw a table.",
    ],
)
@pytest.mark.asyncio
async def test_long_questions_do_not_override_a_request_for_visuals(route, tail):
    task = await _submit(route, _SCENARIO + tail)
    assert not task["prefer_immediate_text"] and not task["prefer_balanced_text"]
    assert task["presentation_choices"]


@pytest.mark.asyncio
async def test_page_scope_does_not_opt_into_lower_effort(route):
    task = await _submit(route, _SCENARIO, page_context={"problem_id": 21})
    assert not task["prefer_balanced_text"]
    assert "代回全部约束" not in task["model_task"]
