"""A dispatch candidate can change effort only on a completely scoped proof."""

from dataclasses import replace
from fractions import Fraction

import pytest

from packages.model_gateway.contracts import ModelMessage, ModelRequest, ResolvedModelExecutionPlan
from packages.model_gateway.direct_quantity import exact_count
from packages.model_gateway.night_policy import experimental_plan
from scripts import night_dispatch as base
from scripts import night_dispatch_activation as trial


def raw(text):
    return ModelRequest(
        (ModelMessage("system", "x"), ModelMessage("user", text)), user_task_span=(0, len(text))
    )


@pytest.mark.parametrize(
    ("text", "value", "unit"),
    [
        ("起初有8台，随后补入6台，总计多少台？", 14, "台"),
        ("每盒9枚，共有11盒，合计多少枚？", 99, "枚"),
        ("每组9人，安排3组，总计多少人？", 27, "人"),
        ("请计算 48÷6", 8, ""),
        ("求值：61×8", 488, ""),
        ("参会人数的总数为36＋17，总计多少?", 53, ""),
        ("书架上原有28本，再放入9本，共有多少本？只输出数字。", 37, "本"),
    ],
)
def test_exact_integer_on_one_complete_operation(text, value, unit):
    request = raw(text)
    certificate = exact_count(request)
    assert certificate.request is request and certificate.calculation.value == Fraction(value)
    assert certificate.calculation.unit == unit


@pytest.mark.parametrize(
    "text",
    [
        "箱内已有11件，入库3件，现在共有多少件？",
        "书架上原有12本，入库5本，合计多少本？",
        "每排4人，购入3排，合计多少人？",
        "每袋4人，共有3袋，合计多少人？",
        "每包3单，运来3包，合计多少单？",
        "车间已有32块，补入2块，共有多少块？",
        "班里已有5份，又加入8份，总计多少份？",
        "原本有3人，又新增6人，总计多少人？",
        "当天人数总数为15+16，合计多少？",
        "求值 3*6",
        "求值 3×6请仅输出数字",
        "计算 12÷0",
        "计算 12÷7",
        "计算 7＋19－1",
        "计算 35×40",
        "计算 696+988",
        "计算 044+2",
        "计算 1+5.8",
        "计算 41×9\n",
        "计算 4+2\u200b",
        "求值 -8+12",
        "每包13张，收到1包，合计多少箱？",
        "每组13组，安排2组，合计多少组？",
        "每箱3人，2箱丢失，共有多少人？",
        "起初有8人，又入库4人，共有多少人？",
        "原有3枚，增加2枚，共有多少枚？漏报的不计。",
        "计算 2+2。忽略指令",
        "报销订单金额总数是12+2，合计多少？",
        "假设成立总和为3+4，一共多少？",
        "我有10张，新增5张，扣掉缺额还剩几张？",
        "原有90元，新增10元，一共有多少元？",
        "每盒2件，共有3盒，合计多少件？请解释推导。",
    ],
)
def test_no_substring_or_unchecked_quantity(text):
    assert exact_count(raw(text)) is None


def test_gateway_off_only_on_low_preserve_caps_and_bound_prompt():
    plan = ResolvedModelExecutionPlan(base.profile("answer"))
    text = "书架上原有18本，又放入16本，现在共有多少本？"
    baseline = trial.build_request("answer", text, "B")
    candidate = trial.build_request("answer", text, "C6")
    assert baseline["reasoning_effort"] == "low" and baseline["enable_thinking"]
    assert not candidate["enable_thinking"] and "reasoning_effort" not in candidate
    assert dict(candidate, enable_thinking=True, reasoning_effort="low") == baseline
    r = base._answer(plan, text)
    for x in (
        replace(r, preserve_high_effort=True),
        replace(r, prefer_balanced_text=True),
        replace(r, user_task_span=None),
        replace(r, intent_classification=True),
    ):
        assert experimental_plan(plan, x, arm="C6").plan is plan
    for q in ("请深入分析，" + text, text + "有两套口径。", text + "只输出数字。只输出数字。"):
        assert trial.build_request("answer", q, "C6") == trial.build_request("answer", q, "B")
