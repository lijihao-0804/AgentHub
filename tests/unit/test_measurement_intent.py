"""A reported trend and a request for its validation are not the same task."""

import pytest

from packages.core.measurement_intent import measurement_audit
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.effort import choose_effort
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]

_REPORT = (
    "培训系统调整了课程顺序，报表的算法是把各班达标率直接平均。"
    "本月新开了许多小班，逐条原始记录还在。如何验证整体达标率真的变高了？"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question",
    [
        _REPORT,
        "几个仓库各自报告出库用时的中位数，能从原始出库明细怎么核实所有货物的整体表现？",
        "每组今早都汇报了分位数。我能拿到每组的样本，如何判断总体指标改善了？",
        "车队每天按车公布的 p90 有了变化，逐笔记录还在。如何复核合并后是否真的有变化？",
    ],
)
async def test_reconstruct_same_population_before_explaining_a_trend(route, question):
    await route.send(input_text=question, presentation="interactive-v1")
    sent = route.submit.await_args.kwargs
    task = sent["model_task"]
    assert task.count(question) == 1
    assert "未知量保持未知" in task and "同一口径" in task and "唯一条件" in task
    assert not sent["prefer_immediate_text"]
    assert choose_effort(ModelRequest((ModelMessage("user", question),))) == "low"


@pytest.mark.parametrize(
    "extra",
    ["请证明。", "请给反例。", "具体是多少？", "详细讨论。", "能否归因于调整？", "给出代码。"],
)
def test_multiple_jobs_do_not_enter_short_method(extra):
    assert measurement_audit(_REPORT)
    assert not measurement_audit(_REPORT + extra)


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["请用表格演示。", "给我画柱状图。", "请展示可交互图解。"])
async def test_measurement_audit_does_not_cancel_an_explicit_view(route, extra):
    await route.send(input_text=_REPORT + extra, presentation="interactive-v1")
    sent = route.submit.await_args.kwargs
    assert sent["presentation_choices"] and not sent["redact_interactive"]


def test_strict_depth_request_cannot_be_masked_by_report_terms():
    assert choose_effort(ModelRequest((ModelMessage("user", _REPORT + "请严格证明。"),))) == "high"
