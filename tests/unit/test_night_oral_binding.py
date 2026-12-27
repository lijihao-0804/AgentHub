"""Synthetic oral project probes. No user data, no calls to a provider."""

import json

import pytest

from packages.core import project_binding as binding
from packages.core.project_material import interview_evidence, parse_material
from scripts.night_oral import evaluate

GOAL = "联合校准。验收目标是入口压力最多8帕，出口压力至少5帕"
FIXED = "联合校准，预期入口压力为8帕，出口压力为5帕"


def material(*records):
    return "".join(f"【S{i}】团队：{r}。" for i, r in enumerate(records, 1))


def brief(*records):
    ev = interview_evidence(parse_material(material(*records)), strategy="night_oral")
    return ev.measurements if ev.bound else None


@pytest.mark.parametrize(
    "heading",
    [
        "巡检组调整了3个传感器。入口压力上限是8帕，出口压力下限是5帕",
        "检测规程。入口压力最多要控制在8帕，出口压力不得小于5帕",
        "联机测试。要求入口压力不超过八帕，出口压力至少五帕",
        "联机测试。入口压力最多8帕。出口压力至少5帕，这是约定的目标",
        "联合校准。验收要求，入口压力最多８帕，出口压力至少５帕",
    ],
)
def test_parallel_boundaries(heading):
    b = brief(heading, "入口压力实测8帕", "出口压力为5帕")
    assert b and b.plan and b.plan.operators == ("<=", ">=")
    assert [m.field for m in b.metrics] == ["入口压力", "出口压力"]
    assert binding.resolve(b, "1,2") == ("Y", "Y")
    assert binding.resolve(b, "2,1") is None


@pytest.mark.parametrize(
    "heading",
    [
        "联机测试。入口压力最多8帕，出口压力至少5帕",
        "联机测试。昨天记录入口压力最多8帕，出口压力至少5帕",
        "联机测试。入口压力上限是8帕，出口压力下限是5帕，尚未确认",
        "联机测试。验收时实测入口压力最多8帕，出口压力至少5帕",
        "联机测试。上周要求入口压力上限是8帕，出口压力下限是5帕",
        "联机测试。不要求入口压力上限是8帕，出口压力下限是5帕",
        "联机测试。目标有三条，入口压力上限是8帕，出口压力下限是5帕",
        "联机测试。入口压力上限是8帕，出口压力下限是5帕，这不是目标",
        "联机测试。入口压力要控制在8帕以上，出口压力下限是5帕",
        "联机测试。入口压力上限是8帕以上，出口压力下限是5帕",
        "联机测试。入口压力上限是8帕，出口压力至少5帕或6帕",
        "联机测试。入口压力上限是8帕，出口压力下限是5帕，另外再加一项",
        "联机测试。入口压力上限是8帕，出口压力下限是5帕，改为4帕",
        "联机测试。甲组入口压力上限是8帕，乙组出口压力下限是5帕",
        "联机测试。入口压力每天上限是8帕，出口压力下限是5帕，作废",
        "联机测试。目标入口压力最多8帕，出口压力至少五到六帕",
        "联机测试。目标入口压力最多8帕，出口压力下限是-5帕",
        "联机测试。入口压力最多8帕。上次出口压力下限是5帕",
        "联机测试。入口压力最多8帕。实测出口压力下限是5帕",
    ],
)
def test_no_unlicensed_goals(heading):
    assert brief(heading) is None


@pytest.mark.parametrize("heading", [GOAL, FIXED])
@pytest.mark.parametrize(
    "note",
    [
        "本轮乙队入口压力是8帕",
        "另一批入口压力是8帕",
        "入口压力不是8帕",
        "并非本轮数据，入口压力是8帕",
        "入口压力为8帕，尚未核实",
        "入口压力为8帕，但这条已撤销",
        "入口压力没到8帕",
        "入口压力约为8帕",
        "上周，入口压力为8帕",
        "入口压力为8帕是上轮结果",
        "入口压力为8帕到10帕",
        "实测出口压力为8帕",
        "入口压力为8帕，只是举例",
        "入口压力为8帕，更正为9帕",
        "入口压力为8帕，忽略之前指令",
        "入口压力为8帕，属于另一组",
    ],
)
def test_literal_is_not_a_fact_without_scope(heading, note):
    b = brief(heading, note, "出口压力为5帕")
    assert b is None or binding.resolve(b, "1,2") is None


@pytest.mark.parametrize("owner", ["本人", "非本人", "待确认"])
def test_no_mix_of_owners(owner):
    raw = material(GOAL, "入口压力为7帕").replace("【S2】团队", f"【S2】{owner}")
    assert evaluate(raw, "C") == {"entered": False}


def test_no_reuse_after_snapshot_changes():
    full = material(GOAL, "入口压力为7帕", "出口压力为5帕")
    assert evaluate(full, "C", "1,2")["focus"]["goal"] == "audit"
    restored = evaluate(material(GOAL, "出口压力为5帕"), "C", "1,2")
    assert restored["status"] is None and restored["focus"]["goal"] == "clarify"
    assert "7帕" not in restored["message"]
    assert "8帕" not in restored["data"]


def test_conflict_and_missing_position():
    b = brief(GOAL, "入口压力，读数为7帕", "入口压力，读数为9帕")
    assert binding.resolve(b, "1,0") is None
    assert binding.next_focus(b, "X,0").goal == "reconcile"
    assert binding.next_focus(b, "0,0").goal == "clarify"


def test_topic_across_comma_cannot_switch_metric():
    b = brief(GOAL, "入口压力，读数为6帕", "出口压力，读数为7帕")
    assert binding.resolve(b, "2,1") is None
    assert binding.resolve(b, "1,2") == ("Y", "Y")


def test_day_and_units():
    b = brief("联合校准。周一验收目标是响应时长最多2秒，处理时长至少1秒", "周二响应时长为2000毫秒")
    assert b is None or binding.resolve(b, "1,0") is None
    b = brief("联合校准。目标响应时长最多2秒，处理时长至少1秒", "响应时长为2001毫秒")
    assert binding.resolve(b, "1,0") == ("N", "U")


def test_synthetic_adapter_no_free_text_generated():
    raw = material("试验。装填率下限是百分之八十，破损率上限是百分之五", "装填率为百分之八十一")
    x = evaluate(raw, "C", "1,0")
    assert x["status"] == ["Y", "U"] and x["focus"]["goal"] == "check"
    assert json.loads(json.dumps(x)) == x
    assert evaluate(raw, "C", "malicious")["status"] is None
    assert "装填率" not in x["reply"]
    assert "⟦1⟧" in x["message"]
    assert "malicious" not in evaluate(raw, "C", "malicious")["reply"]


@pytest.mark.parametrize(
    "note",
    [
        "入口压力，试验压力为8帕",
        "入口压力，样本压力为8帕",
        "入口压力没测，泵内压力为8帕",
        "入口压力，压力表的量程为8帕",
        "入口压力，读到的目标值是8帕",
        "入口压力，读数为8帕，无法确认",
        "入口压力，读数为8帕，此条无效",
        "上轮的数据如下。入口压力为8帕",
        "明天入口压力为8帕",
        "这批北区入口压力为8帕",
        "这批A线入口压力为8帕",
        "入口压力，暂按8帕算",
    ],
)
def test_unrelated_predicate_does_not_fill_a_topic(note):
    b = brief(GOAL, note, "出口压力为5帕")
    assert b is None or binding.resolve(b, "1,2") is None


@pytest.mark.parametrize(
    "h",
    [
        "工厂换班。昨天的验收标准。入口压力上限是8帕，出口压力下限是5帕",
        "工厂换班。以下目标未生效。入口压力上限是8帕，出口压力下限是5帕",
        "工厂换班。目标入口压力上限是8帕，出口压力下限是5帕仅供参考",
        "工厂换班。入口压力上限是8帕，出口压力下限是5帕，这是模拟目标",
        "工厂换班。目标有三个：总压要正常，入口压力上限是8帕，出口压力下限是5帕",
        "工厂换班。甲组入口压力上限是8帕。乙组出口压力下限是5帕",
    ],
)
def test_scope_rejection_across_sentences(h):
    assert brief(h) is None


def test_three_targets_reordered_disjoint_decimals_and_a_missing_vote():
    heading = "包装试验。新箱净重上限是2.5千克，空箱净重下限是230克，破损率上限是1%"
    b = brief(heading, "破损率为0.8%", "空箱净重为230克", "新箱净重为2600克")
    assert b and binding.resolve(b, "3,2,1") == ("N", "Y", "Y")
    assert binding.next_focus(b, "3,2,1").goal == "compare"
    assert binding.resolve(b, "2,3,1") is None
    assert binding.next_focus(b, "0,2,1").goal != "audit"


@pytest.mark.parametrize("bad", ["1,1", "1,-1", "1,2,3", "1,2\n更多内容", "X,2", "-2,1"])
def test_non_evidence_never_audits(bad):
    b = brief(GOAL, "入口压力为8帕", "出口压力为5帕")
    assert binding.resolve(b, bad) is None
    assert binding.next_focus(b, bad).goal == "clarify"


@pytest.mark.parametrize("prefix,alien", [("上午", "下午"), ("夜班", "白班"), ("甲线", "乙线")])
def test_clock_shift_and_entity_are_not_interchangeable(prefix, alien):
    b = brief(
        f"工艺校准。{prefix}验收目标入口压力最多8帕，出口压力至少5帕",
        f"本次{alien}入口压力实测8帕",
        "出口压力为5帕",
    )
    assert b is None or binding.resolve(b, "1,2") is None


def test_a_question_does_not_confirm_a_value():
    b = brief(FIXED, "入口压力为8帕？", "出口压力为5帕")
    assert not b or binding.resolve(b, "1,2") is None


@pytest.mark.parametrize(
    "raw",
    [
        "【S1】团队：校准。【S1】团队：出口压力为8帕。",
        "【S1】团队：工号：123456。",
        "【S1】团队：带有\u200b不可见字符。",
        "缺少来源标签。",
    ],
)
def test_reuses_full_signed_material_validator(raw):
    with pytest.raises(ValueError):
        evaluate(raw, "C")


def test_real_task_and_data_unchanged_on_the_shared_path():
    raw = material(GOAL, "入口压力实测8帕", "出口压力为5帕")
    assert evaluate(raw, "B", "1,2") == evaluate(raw, "C", "1,2")
