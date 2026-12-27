"""Synthetic narratives that must stay outside bound measurement selection."""

import pytest

from packages.core.project_material import interview_evidence, parse_material

_HISTORY = "星港分拣本次收到93箱，抽检了17箱。"
_PAIR = "装车数为68箱，留仓数为25箱。"
_GOAL = _HISTORY + "目标是" + _PAIR


def _reject_measurements(material: str) -> None:
    # The sources are syntactically valid. Reject the measurement interpretation
    # while preserving the ordinary project selector's ownership and scope rules.
    evidence = interview_evidence(parse_material(material), strategy="bound")
    assert not evidence.bound
    assert not evidence.measured
    assert evidence.measurements is None
    assert evidence == interview_evidence(parse_material(material), strategy="current")


@pytest.mark.parametrize(
    "ending",
    [
        pytest.param(_PAIR, id="observations-only"),
        pytest.param("实测" + _PAIR, id="actuals-not-goals"),
        pytest.param("没有设置目标。" + _PAIR, id="explicitly-no-goal"),
        pytest.param("原计划已作废。原计划" + _PAIR, id="withdrawn-before"),
        pytest.param("期望" + _PAIR + "上述期望已作废。", id="withdrawn-after"),
        pytest.param("并非计划" + _PAIR, id="negated-plan"),
        pytest.param("目标是装车数为68箱。", id="one-goal-after-many-numbers"),
        pytest.param("预计装车数为68箱。实测留仓数为25箱。", id="one-goal-one-result"),
        pytest.param("计划装车数为68箱，留仓数待定。", id="missing-scalar"),
        pytest.param("目标是装车数为68箱或72箱，留仓数为25箱。", id="alternative-values"),
        pytest.param("期望装车数为60至68箱，留仓数为25箱。", id="range"),
        pytest.param("预计装车数为68箱，装车数为25箱。", id="same-field-twice"),
        pytest.param("目标是" + _PAIR + "另一套目标是装车数为72箱，留仓数为21箱。", id="two-plans"),
        pytest.param("计划甲组装车数为68箱，乙组留仓数为25箱。", id="different-teams"),
        pytest.param("目标是星港装车数为68箱，月港留仓数为25箱。", id="different-sites"),
        pytest.param("预计装车数和留仓数合计为93箱。", id="combined-total"),
        pytest.param("计划装车数和留仓数均为25箱。", id="shared-value"),
        pytest.param("目标是装车数与留仓数合计为93箱，破损数为2箱。", id="merged-plus-scalar"),
        pytest.param("期望装车数为68，留仓数为25箱。", id="missing-unit"),
        pytest.param("目标是装车数为68箱/小时，留仓数为25箱。", id="rate-as-count"),
        pytest.param("预计装车数为68秒，留仓数为25箱。", id="duration-as-count"),
        pytest.param("计划耗时为68箱，留仓数为25箱。", id="count-as-duration"),
        pytest.param("目标是装车数为68箱，留仓数为25箱或25件。", id="alternative-units"),
        pytest.param("计划装车68箱，留仓25箱。该计划已撤回。", id="spoken-withdrawal"),
        pytest.param("期望装车68箱，另外25箱是上周的实测。", id="spoken-historical-count"),
        pytest.param("目标装车68箱或70箱，留仓25箱。", id="spoken-ambiguous-count"),
        pytest.param("预计甲组装车68箱，乙组留仓25箱。", id="spoken-mixed-subjects"),
        pytest.param("计划装车和留仓共93箱，退货2箱。", id="spoken-aggregate"),
        pytest.param("预计耗时68公斤，留仓25箱。", id="spoken-incompatible-unit"),
    ],
)
def test_context_counts_cannot_complete_an_invalid_goal(ending):
    _reject_measurements("【S7】团队：" + _HISTORY + ending)


@pytest.mark.parametrize("owner", ["本人", "非本人", "待确认"])
@pytest.mark.parametrize("on_heading", [True, False], ids=["heading", "observation"])
def test_non_team_record_cannot_inherit_team_scope(owner, on_heading):
    heading, note = (owner, "团队") if on_heading else ("团队", owner)
    _reject_measurements(f"【S7】{heading}：{_GOAL}【S2】{note}：星港分拣本次装车数为68箱。")


@pytest.mark.parametrize(
    "material",
    [
        pytest.param(
            "【S7】团队：" + _HISTORY + "计划装车数为68箱。【S2】团队：留仓数为25箱。",
            id="no-borrowing-across-sources",
        ),
        pytest.param(
            "【S7】团队：" + _GOAL + "【S2】团队：月港分拣本次装车数为68箱。",
            id="observation-from-other-project",
        ),
        pytest.param(
            "【S7】团队：" + _GOAL + "【S2】团队：上述目标已作废，本次装车数为68箱。",
            id="later-source-withdraws-goal",
        ),
    ],
)
def test_additional_records_cannot_authorize_an_invalid_brief(material):
    _reject_measurements(material)
