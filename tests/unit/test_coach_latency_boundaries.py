"""Fresh synthetic Coach requests distinguish investigation plans from deductions."""

from dataclasses import replace

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import prefer_immediate_text, requires_deep_answer
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.effort import _question, choose_effort
from tests.unit import test_coach_v1_material

route = test_coach_v1_material.route

_PLANS = {
    "triage": "线上偶尔搜不到刚发布的商品，怎么排查？",
    "evidence": "闸门偶尔没有抬起。为了定位故障，还需要哪些证据？",
    "causes": "展厅更换了感应器和灯具后亮度不稳，如何区分是采样漂移还是灯具老化？",
    "controls": "水泵换了控制器后噪声变大，如何设计对照实验排查原因？",
    "constraints": "在不能重启服务的前提下，队列偶发积压，给我排查步骤。",
    "numbers": "机房有3台采集器，只有2号偶尔离线，怎么定位故障？",
    "short": "给个排障思路。",
    "frequency": "每天生成的运维报表里有一条信息偶尔丢失，怎么排查一台机器上的采集任务？",
    "causal-plan": "两组传送带换了不同皮带后速度有差异，如何排查因果关系？",
    "disambiguate": "烤箱换了探头后读数偏高，怎样验证是探头偏移还是温控器故障？",
    "long": (
        "巡检站有时能打开仓库门却收不到状态更新，过一会儿会自行恢复，现场人员没有改动过设置。"
        "如何逐层排查？先查哪些记录？"
    ),
    "negated": "不用深入推理，线上缩略图偶尔不显示，给我定位思路。",
    "quoted": "备注写着“严格证明最优性”，我只想知道如何定位上传失败。",
}

_DEDUCTIONS = {
    "spoken-quantities": "线上如何排查？每秒进八百条，每秒只能处理五百条，十分钟后积压多少条？",
    "interleavings": "如何排查重复计数？两个线程各读旧值加一后写回，列出全部可能结果。",
    "explicit": "线上偶尔搜不到刚发布的商品，怎么排查？请深入推理。",
    "formal": "给出链路排查方法，并严格推导误判概率的上界。",
    "optimum": "为六条支路设计排查顺序，并证明最坏情况下检查次数的最优性。",
    "enumerate": "如何排查开关误触？甲乙各可开关，不能同时开，请枚举所有可能的状态。",
    "transitions": "给出排查步骤。栈初始为空，依次压入甲和乙，随后弹出一次，最后剩下什么？",
    "calculation": "如何定位批处理延迟？每批32件，每件耗时7毫秒，串行跑5批，计算总耗时。",
    "compound": "给我排查方法，再算出每秒读12条、每秒写8条，持续15秒后新增多少积压。",
    "proof": "如何排查重放问题？请构造一个反例，证明该校验不能保证只执行一次。",
    "unique": "如何排查丢包？已知甲早于乙，乙早于丙，严格推导唯一顺序。",
    "causal-proof": "如何排查因果关系？请证明现有观测足以唯一确定故障源。",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, expected",
    [
        pytest.param(text, level, id=name)
        for level, cases in (("low", _PLANS), ("high", _DEDUCTIONS))
        for name, text in cases.items()
    ],
)
async def test_coach_effort_boundary(route, text, expected):
    await route.send(input_text=text, presentation="interactive-v1")
    submitted = route.submit.await_args.kwargs
    assert submitted["input_text"] == text
    task = submitted["model_task"] or text
    assert task.count(text) == 1
    assert _question(task) == _question(text)
    request = ModelRequest(
        messages=(ModelMessage(role="user", content=task),),
        prefer_immediate_text=submitted["prefer_immediate_text"],
        prefer_balanced_text=submitted["prefer_balanced_text"],
    )
    start = task.index(text)
    bound = replace(request, user_task_span=(start, start + len(text)))
    assert not request.prefer_immediate_text
    assert (choose_effort(request), choose_effort(bound)) == (expected, expected)


@pytest.mark.parametrize(
    "text, level",
    [
        ("红排在蓝之前，绿排在红之前，蓝之后是黄，谁排第二？", "high"),
        ("甲比乙多三枚，乙比丙少两枚，三人共十六枚，甲有多少枚？", "high"),
        ("解释一下一个对象的生命周期。", "off"),
        ("不需要严格证明，只说什么是偶数。", "off"),
        ("什么是严格证明。", "low"),
        ("请翻译《笔记：逐步推导》。", "off"),
        ("不要举例但请仔细分析递归为何会终止。", "high"),
    ],
)
def test_sentence_shape_across_orthography(text, level):
    request = ModelRequest(messages=(ModelMessage(role="user", content=text),))
    assert choose_effort(request) == level


@pytest.mark.parametrize(
    "text, deep",
    [
        ("请仔细分析数据库断电后为什么会丢记录？", True),
        ("请翻译《笔记：逐步推导》。", False),
        ("不需要严格证明，只说什么是偶数。", False),
        ("不要举例但请详细分析递归为何会终止。", True),
        ("不要详细分析原因。", False),
    ],
)
def test_deep_directive_survives_contrast_but_not_quotes(text, deep):
    turn = CoachTurn(input_text=text, client_token="a" * 32)
    assert requires_deep_answer(turn) is deep
    if deep:
        assert not prefer_immediate_text(turn)


def test_domain_artifact_does_not_force_a_view_but_an_explicit_table_does():
    from apps.api.coach_presentation import plan_presentation

    text = (
        "每天早上生成的巡检报表偶尔缺一份统计，我只有两份原始记录和一个操作时间。"
        "如何设计排查路径并验证修复？"
    )
    turn = CoachTurn(input_text=text, client_token="a" * 32, presentation="interactive-v1")
    assert plan_presentation(turn) is None
    assert plan_presentation(turn.model_copy(update={"input_text": text + "请生成一张对照表。"}))
