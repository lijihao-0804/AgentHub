"""Spoken goal forms, with the same binding checks as a submitted team brief."""

import pytest

from packages.core.project_binding import resolve
from packages.core.project_material import interview_evidence, parse_material


def _brief(heading, *observations):
    raw = "".join(f"【S{i}】团队：{line}。" for i, line in enumerate((heading, *observations), 1))
    return interview_evidence(parse_material(raw), strategy="bound").measurements


@pytest.mark.parametrize(
    "phrase,operators",
    [
        ("这次目标就两条，平均耗时至多8秒，合格率至少得有90%", ("<=", ">=")),
        ("我们把验收目标定为平均耗时正好8秒，合格率恰好是90%", ("=", "=")),
        ("希望能把平均耗时压到8秒以内，合格率也不能低于90%", ("<=", ">=")),
        ("这轮要把平均耗时控制在8秒以内，合格率得达到90%以上", ("<=", ">=")),
        ("我们把平均耗时控制在8秒以内作为目标，合格率则要求至少达到90%", ("<=", ">=")),
        ("平均耗时不得超过8秒，合格率要求恰好90%", ("<=", "=")),
        ("本轮的平均耗时必须正好是8秒，合格率至少要达到90%", ("=", ">=")),
        ("目标有两项：平均耗时最多允许8秒，合格率下限是90%", ("<=", ">=")),
        ("目标平均耗时为8秒，合格率目标是不低于90%", ("=", ">=")),
        ("平均耗时目标不超过8秒，合格率要求至少90%", ("<=", ">=")),
        ("本轮验收就看这两样，平均耗时最多8秒，合格率至少90%", ("<=", ">=")),
        ("验收目标是平均耗时压到8秒以内，合格率保持在90%以上", ("<=", ">=")),
        ("这轮交付时，平均耗时不得多于8秒，合格率得有至少90%", ("<=", ">=")),
        ("本次验收，平均耗时最多8秒，合格率至少90%", ("<=", ">=")),
        ("平均耗时要恰好8秒，合格率也要正好90%", ("=", "=")),
        ("这次定的平均耗时最多8秒，合格率至少90%", ("<=", ">=")),
        ("本轮测试定的平均耗时最多8秒，合格率至少90%", ("<=", ">=")),
        ("平均耗时定的是整整8秒，合格率定的是整整90%", ("=", "=")),
        ("这轮，平均耗时定的是8秒，合格率定的是90%", ("=", "=")),
        ("目标本期项目的平均耗时严格等于8秒，合格率恰好90%", ("=", "=")),
    ],
)
def test_predicate_words_are_never_part_of_the_projected_field(phrase, operators):
    brief = _brief("小组换了3批材料。" + phrase)
    assert brief and brief.plan
    assert brief.plan.fields == (("平均耗时", "8", "秒"), ("合格率", "90", "%"))
    assert brief.plan.operators == operators


def test_spoken_readout_and_recheck_preserve_direction_and_boundary():
    brief = _brief(
        "我们调整了配比。验收目标有两条，平均耗时最高8秒，合格率最低90%",
        "这一轮跑完才看表，读出的平均耗时是8秒",
        "这批逐件核验，最后核出的合格率是89%",
    )
    assert brief and resolve(brief, "1,2") == ("Y", "N")
    assert resolve(brief, "2,1") is None


def test_compound_unit_remains_atomic_for_a_rate():
    brief = _brief(
        "换了一套装置。验收要求流量不低于6升/分钟，耗时至多2秒",
        "本次流量为6升/分钟",
        "本次耗时为2秒",
    )
    assert brief and brief.metrics[0].unit == "升/分钟"
    assert resolve(brief, "1,2") == ("Y", "Y")


@pytest.mark.parametrize(
    "phrase",
    [
        "平均耗时8秒，合格率90%",
        "实测平均耗时最高8秒，合格率最低90%",
        "目标有三条，平均耗时最多8秒，合格率至少90%",
        "目标平均耗时正好8秒以内，合格率至少90%",
        "目标平均耗时不得超过8秒以上，合格率至少90%",
        "目标平均耗时最多允许8秒以内，合格率至少90%",
        "目标平均耗时控制在8秒，合格率至少90%",
        "目标平均耗时不到8秒，合格率至少90%",
        "目标平均耗时最多8秒，合格率得达到90%以下",
        "目标平均耗时最多8秒，合格率不能达到90%以上",
        "目标平均耗时最多8秒，合格率至少90%到九十五%",
        "目标平均耗时最多8秒，合格率原要求至少90%",
        "不希望平均耗时最多8秒，合格率至少90%",
        "这轮要把平均耗时控制在8秒以内，另一组的合格率必须达到90%",
        "平均耗时实测为8秒，合格率要求至少90%",
        "上轮平均耗时最多8秒，合格率要求至少90%",
        "平均耗时最高8秒，合格率要求至少90%",
        "昨天平均耗时不得超过8秒，合格率要求至少90%",
        "甲组的平均耗时必须正好是8秒，乙组的合格率最低90%",
        "目标平均耗时无须达到8秒，合格率至少90%",
        "目标平均耗时至少达到8秒以上，合格率至少90%",
        "目标平均耗时保持在8秒，合格率至少90%",
        "目标平均耗时最多8秒，合格率不再要求至少90%",
        "目标完成数至少6件/分钟，平均耗时最多8秒",
    ],
)
def test_ambiguous_or_competing_predicates_fail_closed(phrase):
    assert _brief("小组换了3批材料。" + phrase) is None


@pytest.mark.parametrize(
    "note",
    [
        "另一组测得平均耗时为8秒",
        "抽检实际平均耗时为8秒",
        "乙队最后核出的平均耗时为8秒",
    ],
)
def test_readout_does_not_erase_alien_subjects(note):
    assert _brief("现场调整。目标平均耗时最多8秒，合格率至少90%", note) is None


def test_historical_readout_cannot_prove_current_goal():
    brief = _brief("现场调整。目标平均耗时最多8秒，合格率至少90%", "上周读出的平均耗时为8秒")
    assert brief is None or resolve(brief, "1,0") is None


@pytest.mark.parametrize(
    "phrase",
    [
        "上次验收，平均耗时不得多于8秒，合格率不得少于90%",
        "本次验收，实测平均耗时最多8秒，合格率至少90%",
        "本次验收，平均耗时最多8秒，合格率90%",
        "本次验收，平均耗时不要正好8秒，合格率要正好90%",
        "本次验收，平均耗时最多8秒，合格率不得少于90%，尚未确认",
        "本次验收，平均耗时不得多于8秒，合格率不用达到90%",
        "本次验收，平均耗时最多8秒，合格率至少90%或更多",
        "昨天平均耗时要正好8秒，合格率要正好90%",
        "本轮记录，平均耗时最多8秒，合格率至少90%",
        "本轮并未定的平均耗时最多8秒，合格率至少90%",
        "这次参考上轮定的平均耗时最多8秒，合格率至少90%",
        "验收结束，平均耗时最多8秒，合格率至少90%",
        "这次验收时，平均耗时最多8秒，合格率不应少于90%",
    ],
)
def test_parallel_reports_or_uncertain_targets_are_not_goals(phrase):
    assert _brief("实验准备。" + phrase) is None


@pytest.mark.parametrize("prefix", ["同一批的", "同一段的", "同一轮复测的"])
def test_same_object_readout(prefix):
    brief = _brief("现场调整。目标平均耗时最多8秒，合格率至少90%", prefix + "合格率为91%")
    assert brief and resolve(brief, "0,1") == ("U", "Y")


@pytest.mark.parametrize("prefix", ["同一批的另一组", "同一批的抽样", "同一段的历史"])
def test_scope_change_after_reference(prefix):
    assert _brief("现场调整。目标平均耗时最多8秒，合格率至少90%", prefix + "合格率为91%") is None


def test_completion_is_part_of_a_bounded_field():
    brief = _brief(
        "现场调整。首批交付时，完成数量得有至少8件，完成比例也得有至少90%",
        "首批交付的完成数量为8件",
        "首批交付的完成比例为90%",
    )
    assert brief and [m.field for m in brief.metrics] == ["完成数量", "完成比例"]
    assert resolve(brief, "1,2") == ("Y", "Y")
