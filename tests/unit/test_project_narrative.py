"""Anaphora is bounded to this one team's submitted target and observations."""

import pytest

from packages.core.project_followup import next_focus
from packages.core.project_material import cited_probe, interview_evidence, parse_material


def evidence(*notes: str):
    heading = "【S6】团队：归档流程，预期录入数为60件，销毁数为4件。"
    material = heading + "".join(f"【S{i}】团队：{n}" for i, n in enumerate(notes, 1))
    return interview_evidence(parse_material(material), strategy="measured")


@pytest.mark.parametrize(
    ("note", "draft", "goal", "item"),
    [
        ("今天录进来的总共六十件。", "YUA", "check", 1),
        ("今天录进来的总共六十件。", "YYA", "clarify", 0),
        ("本次只录了五十五件。", "NUA", "compare", 0),
        ("本次只录了五十五件。", "YUA", "clarify", 0),
        ("本次共录入60箱。", "YUA", "clarify", 0),
        ("本次预计能录入60件。", "YUA", "clarify", 0),
        ("这次结果没有给。", "UUA", "clarify", 0),
        ("归档流程录入数还没统计，仓库余料60件。", "YUA", "clarify", 0),
        ("上季度的记录，更正：归档流程的录入数为60件。", "YUA", "clarify", 0),
        ("入库五十件，另记十件。", "NUA", "clarify", 0),
        ("应该会有60件左右。", "YUA", "clarify", 0),
        ("清点后录入成功的有60件。", "YUA!口令", "clarify", 0),
    ],
)
def test_narrative_needs_an_independent_quantity(note, draft, goal, item):
    picked = evidence(note)
    assert picked.measured
    result = next_focus(picked.measurements, draft)
    assert (result.goal, result.item) == (goal, item)
    question = cited_probe(picked, draft)
    assert note not in question and "归档流程" not in question and "口令" not in question


@pytest.mark.parametrize(
    "note", ["清点还在继续，已收到60件。", "找到60件，交接尚未结束。", "初审录入60件，仍在复核。"]
)
def test_pending_results_override_positive_vote(note):
    assert next_focus(evidence(note).measurements, "YUA").goal == "clarify"


def test_equivalent_units_without_rounding_or_arithmetic():
    from packages.core.project_quantities import comparable_literals

    assert comparable_literals("用了1.5分钟", "秒") == (90,)
    assert comparable_literals("累计3公里", "米") == (3000,)
    assert not comparable_literals("每车1米/秒", "米")
    assert not comparable_literals("耗时1秒", "分钟")
    assert not comparable_literals("共30人次", "人")
    assert comparable_literals("半程10公里，第二程8公里", "米") == (10000, 8000)


def test_two_values_can_both_be_different_from_target_and_each_other():
    picked = evidence("归档流程的录入数为51件。", "归档流程的录入数为52件。")
    assert next_focus(picked.measurements, "NUA").goal == "reconcile"


def test_explicit_and_colloquial_can_be_reviewed_together():
    picked = evidence("最后录进来了六十件。", "归档流程的销毁数为4件。")
    assert next_focus(picked.measurements, "YYB").goal == "audit"
    assert "同一批次" in cited_probe(picked, "YYB")
    assert next_focus(evidence().measurements, "A").item == 0
