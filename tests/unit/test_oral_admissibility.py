"""Admissibility precedes both automatic mapping and model nominations."""

from __future__ import annotations

import json

import pytest

from packages.core.project_material import ClarifyingEvidence, interview_evidence, parse_material
from packages.core.project_nomination import NominatedEvidence, propose
from scripts.night_oral import evaluate

GOAL = "【S2】团队：送样次数至少28次，检验时长顶多55分钟。"
READING = "【S5】团队：送样次数实测31次。"
FORCED = '[["送样次数",1,"次",3],["检验时长",2,"分钟",0]]'


@pytest.mark.parametrize(
    "warning",
    [
        "这其实不是我们组报的。",
        "听说这些数字是真的。",
        "这是第三方的读数。",
        "只有部分样本。",
        "尚未验收。",
        "样本记录不完整。",
        "我是转述的。",
        "我们只统计了其中一部分。",
        "原始数据未核实。",
        "本次只计入一批。",
        "团队说是演练。",
        "数据是估算，不能代表全量。",
    ],
)
@pytest.mark.parametrize("position", ["first", "last", "adjacent"])
def test_all_segments_are_checked_before_either_branch(warning, position):
    if position == "first":
        raw = GOAL.replace("团队：", "团队：" + warning) + READING
    else:
        raw = GOAL + READING + ("【S9】团队：" if position == "last" else "") + warning
    src = parse_material(raw)
    assert propose(src) is None
    assert not evaluate(raw, "H", FORCED)["entered"]
    assert isinstance(interview_evidence(src, strategy="evidence_oral"), ClarifyingEvidence)


def test_revoke_outranks_non_authoritative_warning():
    raw = GOAL + READING + "尚未验收。【S1】团队：不再授权引用。"
    with pytest.raises(ValueError):
        interview_evidence(parse_material(raw), strategy="evidence_oral")
    assert not evaluate(raw, "H", FORCED)["entered"]


@pytest.mark.parametrize(
    "replacement",
    [
        "刚才记错了，核实后送样次数是27次。",
        "【S6】团队：上一条送样次数作废，最终送样次数是27次。",
    ],
)
def test_disavowed_number_not_available_as_a_second_option(replacement):
    raw = GOAL + "【S3】团队：送样次数是31次。" + replacement
    target = interview_evidence(parse_material(raw), strategy="evidence_oral")
    assert isinstance(target, NominatedEvidence)
    new = evaluate(raw, "H", FORCED.replace('"次",3', '"次",4'))
    assert new["status"] == ["N", "U"]
    assert evaluate(raw, "H", FORCED).get("status") != ["Y", "U"]


@pytest.mark.parametrize(
    "unit,actual,field", [("千克", "1600克", "交付重量"), ("千米", "1600米", "铺设距离")]
)
def test_metric_prefix_is_not_a_separate_quantity(unit, actual, field):
    raw = f"【S1】团队：{field}至少2{unit}，排队时长顶多4分钟。【S3】团队：{field}实测{actual}。"
    draft = json.dumps([[field, 1, unit, 3], ["排队时长", 2, "分钟", 0]], ensure_ascii=False)
    r = evaluate(raw, "H", draft)
    assert r["status"] == ["N", "U"]
    assert r["positions"][0]["values"][0] == "1.6"


@pytest.mark.parametrize(
    "replacement",
    [
        "上一条送样次数作废，最终退样次数是27次。",
        "前面的记录作废，最终送样次数是27次。",
        "上一条送样次数作废，最终送样次数是27件。",
        "上一条送样次数作废，最终送样次数是27次。还有争议。",
    ],
)
def test_partial_correction_never_silently_revives_a_prior_value(replacement):
    raw = GOAL + "【S3】团队：送样次数是31次。【S6】团队：" + replacement
    assert not evaluate(raw, "H", FORCED)["entered"]
