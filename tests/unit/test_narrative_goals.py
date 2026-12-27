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
