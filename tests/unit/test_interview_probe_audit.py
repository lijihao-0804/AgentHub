"""Synthetic controls for the real selection, admission and renderer path."""

import json
from uuid import UUID

import pytest

from packages.core.project_material import ProjectTarget, audit_project_target
from scripts.business_interview import RESERVE, WINDOW, project_turn
from scripts.interview_probe_audit import _observe, _projections, audit_pair


@pytest.mark.parametrize(
    ("subject", "field", "unit"),
    [
        ("缓存回填", "平均耗时", "毫秒"),
        ("消息重投", "失败率", "%"),
        ("事务回滚", "成功率", "%"),
        ("向量检索", "召回率", "%"),
        ("限流", "错误率", "%"),
        ("线程池", "队列容量", "项"),
    ],
)
def test_polarity_survives_admission_but_progressive_menu_collides(subject, field, unit):
    start = f"【S8】团队：{subject}已启用。{subject}{field}为15{unit}。"
    second = [
        start + f"【S3】团队：{subject}{p}启用。{subject}{field}为23{unit}。" for p in ("已", "未")
    ]
    third = [
        brief + f"【S6】团队：更正为{subject}{p}启用。{subject}{field}为28{unit}。"
        for brief, p in zip(second, ("未", "已"), strict=True)
    ]
    for briefs, latest, priorities in ((second, "S3", [3, 4]), (third, "S6", [4, 3])):
        report = audit_pair(*briefs)
        assert subject not in json.dumps(report, ensure_ascii=False)
        for name in ("progressive", "focused_current"):
            row = report[name]
            assert row["labels"] == [["S8", latest]] * 2
            assert not row["same_data"]
            assert row["priority"] == priorities
            assert max(row["estimated"]) <= WINDOW - RESERVE
        assert report["progressive"]["same_menu"]
        assert report["progressive"]["shared_options"] == 2
        assert report["focused_current"]["shared_options"] == 0
        for brief in briefs:
            observation = _projections(brief)["progressive"]
            result = audit_project_target(
                observation.visible, ProjectTarget(subject, (field,)), budget_bytes=12800
            )
            assert result["fields"][0]["sources"] == ["S8", latest]
            assert result["fields"][0]["budget_complete"]
            assert result["abstain"]  # Two records do not establish a single value.
    assert report["current"]["labels"] == [["S8", "S6"], ["S8", "S3"]]
    # Only the final answer varies. The previous negative claim outranks or
    # ties the new one in B, despite the explicit correction.
    controlled = audit_pair(
        *(
            second[1] + f"【S6】团队：更正为{subject}{p}启用。{subject}{field}为28{unit}。"
            for p in ("已", "未")
        )
    )
    assert controlled["current"]["same_data"]
    assert controlled["current"]["labels"] == [["S8", "S3"]] * 2
    assert controlled["progressive"]["labels"] == [["S8", "S6"]] * 2
    assert controlled["progressive"]["priority"] == [3, 4]
    assert controlled["progressive"]["same_menu"]
    assert controlled["focused_current"]["shared_options"] == 0


def test_non_target_negation_is_a_counterexample_to_unconditional_rerouting():
    base = "【S8】团队：限流已启用。限流错误率为15%。【S3】团队：限流已启用。限流错误率为23%。"
    report = audit_pair(base + "旁路预警已启用。", base + "旁路预警未启用。")
    assert report["progressive"]["same_menu"]
    assert report["focused_current"]["priority"] == [3, 4]
    assert report["focused_current"]["shared_options"] == 0


def test_single_source_is_not_a_pair_and_typed_inputs_are_out_of_scope():
    first = "【S9】团队：缓存回填已启用。"
    assert audit_pair(first, first)["focused_current"] is None
    with pytest.raises(ValueError, match="Typed"):
        audit_pair(first, first + "【S1】团队：代码：判断阈值。")


def test_budget_payload_must_match_the_actual_selection():
    turn = project_turn("C", "【S1】团队：限流未启用。", run_id=UUID(int=2))
    turn.messages[-1]["content"] = turn.messages[-1]["content"].replace("未启用", "已启用")
    with pytest.raises(ValueError, match="Projection changed"):
        _observe(turn)
