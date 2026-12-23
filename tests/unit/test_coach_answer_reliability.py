"""Check the actual per-turn request, including vetoes and renderer precedence."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_verification import exact_answer_task
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [{}, {"presentation": "interactive-v1"}])
async def test_arithmetic_evidence_is_admitted_once_before_rendering(route, capability):
    text = "请计算 (7.5 - 2) / 3"
    await route.send(input_text=text, **capability)
    route.submit.assert_awaited_once()
    args = route.submit.await_args.kwargs
    task = args["model_task"]
    assert args["input_text"] == text and task.count(text) == 1
    assert "11/6" in task and task.count("以下为核对资料") == 1
    assert not args["material_text"] and not args["presentation_choices"]
    assert args["redact_interactive"] == bool(capability)
    assert not args["prefer_immediate_text"] and not args["prefer_balanced_text"]


@pytest.mark.parametrize(
    "fields",
    [
        {"page_context": {"problem_id": 12}},
        {"study_mode": "hint"},
        {"study_mode": "code", "practice_snapshot": "sample"},
        {"study_mode": "review"},
        {"input_text": "请计算 (7.5 - 2) / 3，画柱状图"},
        {"input_text": "请计算 2026-12-24"},
    ],
)
def test_never_replace_context_or_extract_an_incidental_expression(fields):
    turn = CoachTurn.model_validate(
        dict(client_token="c" * 32, input_text="请计算 (7.5 - 2) / 3") | fields
    )
    assert exact_answer_task(turn) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "checks"),
    [
        (
            "构件涂层减少了开裂，工厂又换了检测设备。怎样分清两种解释？",
            ("新旧两侧", "单改变量", "排除判据", "并存"),
        ),
        (
            "两个接口一起升级后吞吐量下降，如何验证是前端还是后端引起的？",
            ("独立基准", "混杂", "已知与猜测"),
        ),
        (
            "柜子初始空，依次进红箱、出蓝箱、进绿箱。取不到就不变。每一步是什么状态？",
            ("前态", "上步后态", "未生效", "对应步骤"),
        ),
        (
            "每艘船最多载荷5吨，货物都不能拆分。3、3、2吨三件货最少要几艘船？",
            ("可行解", "所有方案", "排除更优解"),
        ),
        ("二次采样时应如何处理相同分值？请只用一句话回答。", ("限长优先", "答完即止")),
    ],
)
async def test_answer_checks_bind_to_task_shape(route, question, checks):
    await route.send(input_text=question, presentation="interactive-v1")
    args = route.submit.await_args.kwargs
    task = args["model_task"]
    assert task.count(question) == task.count("核实附带断言") == 1
    assert all(goal in task for goal in checks)
    assert not args["material_text"]


@pytest.mark.asyncio
async def test_quoted_instruction_is_not_an_incident(route):
    await route.send(
        input_text="帮我改写一句短信：“如何验证新的开关起作用？”", presentation="interactive-v1"
    )
    task = route.submit.await_args.kwargs["model_task"]
    assert "独立基准" not in task and "核实附带断言" not in task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "restrict"),
    [
        ("倒扣的杯子放入水中，纸却没湿，这是怎么回事？", True),
        ("倒扣的杯子放入水中，纸却没湿，这是怎么回事？举个例子。", False),
        ("为什么有的展板看起来像卡片？用口语解释。", True),
        ("为什么气温变化？请用类比详细解释。", False),
    ],
)
async def test_explainer_never_cancels_an_explicit_request(route, question, restrict):
    await route.send(input_text=question, presentation="interactive-v1")
    task = route.submit.await_args.kwargs["model_task"]
    assert ("不另举数字" in task) is restrict
