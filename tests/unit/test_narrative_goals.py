import json

import pytest

from packages.core.project_binding import next_focus, resolve
from packages.core.project_material import interview_evidence, parse_material, selection_data


def evidence(
    *notes,
    heading="周一 09:11 录入 94 单，其中 30 单转入加急。 计划 14:25 前加急签收 22 单，改派 6 单。",
):
    raw = "".join(f"【S{i}】团队：{s}" for i, s in enumerate([heading, *notes], 1))
    return interview_evidence(parse_material(raw), strategy="bound")


SIGN = "周一 13:20 对账，签收的实际有二十二单。"
REDIRECT = "同日 14:24 核对加急记录，已改派五单，并非整批的总数。"


def test_context_numbers_and_deadline_are_never_selectable():
    entry = evidence()
    assert entry.bound
    assert json.loads(selection_data(entry)) == {
        "项目": "加急",
        "指标": [["签收", "单"], ["改派", "单"]],
        "当轮陈述": [],
    }
    b = evidence(SIGN).measurements
    assert next_focus(b, "1,0").item == 1
    assert resolve(b, "0,1") is None
    b = evidence(SIGN, REDIRECT).measurements
    assert resolve(b, "1,2") == ("Y", "N")
    assert next_focus(b, "1,2").goal == "compare"
    b = evidence(SIGN, REDIRECT.replace("五单", "六单")).measurements
    assert next_focus(b, "1,2").goal == "audit"


@pytest.mark.parametrize(
    "note",
    [
        "周一 15:00 复核，签收22单。",
        "同日 12:30 记录，签收上限为22单。",
        "同日 12:30 记录，签收22单以内。",
        "下午 03:05 记录，签收22单。",
        "下午 12:05 记录，签收22单。",
        "上周一 13:05 复核，签收22单。",
        "周二 13:05 复核，签收22单。",
        "同日实测签收22单。",
        "同日 12:30 已签收22单，指全量客户。",
        "同日 12:30 核对整批签收22单。",
    ],
)
def test_missing_out_of_scope_and_late_results_cannot_prove_current_target(note):
    b = evidence(note).measurements
    assert b is not None
    assert resolve(b, "1,0") is None
    assert next_focus(b, "1,0").goal == "clarify"


@pytest.mark.parametrize(
    "context",
    [
        "暂存层写入 45 份。目标输出 30 份、合并 5 份。",
        "实验室收到第一批样品。预计筛查率为90%，耗时为6分钟。",
        "领料记录中有两条来源，验收目标是成品长度4米，成品重量2公斤。",
    ],
)
def test_distinct_domains_do_not_need_project_colon_or_explicit_copula(context):
    ev = evidence(heading=context)
    assert ev.bound and len(ev.measurements.metrics) == 2
    assert not interview_evidence(ev.sources, strategy="measured").bound


def test_weekday_is_checked_even_without_clock_deadline():
    b = evidence(
        "周二 13:05 记录，签收22单。",
        heading="周一录入 94 单，其中 30 单转入加急。计划加急签收 22 单，改派 6 单。",
    ).measurements
    assert b is not None and resolve(b, "1,0") is None


def test_pm_clock_before_the_cutoff_still_counts():
    b = evidence("下午 02:05 记录，签收22单。").measurements
    assert b is not None and resolve(b, "1,0") == ("Y", "U")


@pytest.mark.parametrize(
    "goals",
    [
        "出库率至少90%，累计时间不超过20秒",
        "出库率最低90%，累计时间最长20秒",
        "出库率也不能低于90%，累计时间还不得超过20秒",
        "出库率>=90%，累计时间<=20秒",
        "出库率下限为90%，累计时间上限为20秒",
        "出库率90%以上，累计时间控制在20秒以内",
        "出库率不低于90%，累计时间不得超过20秒",
    ],
)
@pytest.mark.parametrize(
    "rate,seconds,expected",
    [(90, 20, ("Y", "Y")), (91, 19, ("Y", "Y")), (89, 21, ("N", "N")), (91, 21, ("Y", "N"))],
)
def test_closed_bounds_are_checked_locally_after_model_selection(goals, rate, seconds, expected):
    ev = evidence(
        f"本次出库率为{rate}%。",
        f"本次累计时间为{seconds}秒。",
        heading="周转站：目标" + goals + "。",
    )
    assert ev.bound and ev.measurements.plan.operators == (">=", "<=")
    model = json.loads(selection_data(ev))
    assert model["指标"] == [["出库率", "%"], ["累计时间", "秒"]]
    assert resolve(ev.measurements, "1,2") == expected
    assert resolve(ev.measurements, "2,1") is None


@pytest.mark.parametrize(
    "goal",
    [
        "少于",
        "低于",
        "不高于至少",
        "不能少于至多",
        "未达到",
        "并非",
        "大约",
        "高于",
        "不是",
        "大于",
        "不够",
        "至多不超过",
    ],
)
def test_imprecise_or_unimplemented_relations_are_not_equality(goal):
    assert not evidence(heading=f"项目启动。目标进件{goal}35张，发送6张。").bound


@pytest.mark.parametrize(
    "note,can_ask",
    [
        ("同日 12:25 统计，实际改派了5单。", True),
        ("同日 12:25 统计，改派实测为5单。", True),
        ("同日 12:25 统计，实际改派了6单。", False),
        ("同日 12:25 统计，本次抽检实际改派了5单。", False),
        ("同日 12:25 统计，实际改派了5单左右。", False),
        ("同日 12:25 统计，本批预计改派了5单。", False),
        ("同日 12:25 统计，实际改派了5单，另有2单。", False),
        ("同日 16:02 统计，实际改派了5单。", False),
        ("上周一 12:25 统计，实际改派了5单。", False),
    ],
)
def test_missing_vote_can_only_raise_a_conditional_question(note, can_ask):
    b = evidence(SIGN, note).measurements
    assert b is not None
    vote = resolve(b, "1,0")
    assert vote == ("Y", "U")
    focus = next_focus(b, "1,0")
    assert focus.item == 1
    assert focus.goal == ("verify_gap" if can_ask else "check")
    if can_ask:
        assert "如果" in focus.question() and "可能的偏差" in focus.question()
    assert resolve(b, "1,0") == vote
    assert next_focus(b, "0,0").goal == "clarify"
    assert next_focus(b, "1,1").goal == "clarify"


def test_ambiguous_scope_stays_outside_the_binding_path():
    assert not evidence(SIGN, "同日 12:25 统计，抽检实际改派了5单。").bound


def test_bound_that_is_met_or_contradictory_is_not_a_gap():
    heading = "园区试测。目标占用率至少85%，排队时间不超过10分钟。"
    seen = "本次占用率为91%。"
    short = "本次实际排队时间为8分钟。"
    long = "本次实际排队时间为11分钟。"
    for extra, expected in [((long,), "verify_gap"), ((short,), "check"), ((short, long), "check")]:
        b = evidence(seen, *extra, heading=heading).measurements
        assert next_focus(b, "1,0").goal == expected
