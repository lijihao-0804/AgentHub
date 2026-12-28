"""Named measurement alignment can clarify a project, never establish personal credit."""

from dataclasses import replace

import pytest

from packages.core.project_alignment import align
from packages.core.project_material import (
    ClarifyingEvidence,
    Source,
    interview_evidence,
)
from packages.core.project_readings import VerifiedReadings, decision, prompt
from scripts.night_oral import evaluate

GOAL = "我们这轮验收要求是装配时间不超过90分钟，完工数量最低80件。"
TIME = "我按总表核对，装配时间是75分钟。"
ITEMS = "完工数量为86件。"


def example(goal=GOAL, note=TIME, other=ITEMS, roles=("团队", "本人", "团队")):
    return tuple(
        Source(f"S{i}", who, text)
        for i, (who, text) in enumerate(zip(roles, (goal, note, other), strict=True), 1)
    )


def project(ss):
    return interview_evidence(ss, strategy="aligned_oral")


@pytest.mark.parametrize("swap", [False, True])
def test_mixed_roles_require_a_named_observation_and_preserve_the_labels(swap):
    a, b, c = example()
    ss = (a, c, b) if swap else (a, b, c)
    assert isinstance(interview_evidence(ss, strategy="verified_oral"), ClarifyingEvidence)
    ev = project(ss)
    assert type(ev) is VerifiedReadings
    assert ev.revision == "aligned-readings-v1"
    assert ev.reading().vote == ("2,1" if swap else "1,2")
    assert decision(ev, "A")[-1].goal == "audit"
    assert "暂不判断个人贡献" in prompt(ev, "A")
    assert all(f"【{s.label}】" in prompt(ev, "A") for s in ss)
    assert decision(ev, "A，补充其他读数") is None
    assert decision(ev, "B") is None
    with pytest.raises(ValueError):
        replace(ev, revision="unknown").reading()


def test_partially_visible_results_never_fill_the_other_slot():
    ss = example()[:2]
    ev = project(ss)
    assert ev.reading().vote == "1,0"
    assert decision(ev, "A")[-1].goal == "check"
    assert "【S3】" not in prompt(ev, "A")
    material = "".join(f"【{s.label}】{s.ownership}：{s.fact}" for s in ss)
    initial = evaluate(material, "J")
    assert initial["path"] == "readings" and initial["dispatch"]
    assert evaluate(material, "J", "A", authorized=False) == {"entered": False, "reason": "revoked"}
    assert (
        evaluate(material + " ", "J", "A", expected_snapshot=initial["snapshot"])["reason"]
        == "snapshot_changed"
    )
    assert evaluate(material, "J", "A", expected_snapshot=initial["snapshot"])["status"] == [
        "Y",
        "U",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "我负责的装配时间是75分钟。",
        "我经手的装配时间是75分钟。",
        "按已受理申请统计，装配时间为75分钟。",
        "上个自然月装配时间为75分钟。",
        "装配时间的增幅为75分钟。",
        "装配时间未公布，平均停工时间为75分钟。",
        "装配时间环比下降75分钟。",
        "又查到上季度的装配时间是75分钟。",
    ],
)
@pytest.mark.parametrize("roles", [("团队", "本人", "团队"), ("团队",) * 3])
def test_earlier_routes_cannot_rescue_an_excluded_quantity(text, roles):
    ss = example(note=text, roles=roles)
    assert align(ss) is None
    assert isinstance(project(ss), ClarifyingEvidence)


@pytest.mark.parametrize(
    "text",
    [
        "我按总表核对，装配时间为75件。",
        "我按总表核对，装配时间先是75分钟，后来加到83分钟。",
        "我按总表核对，预计装配时间为75分钟。",
        "我按总表核对，装配时间耗费的等待时间为75分钟。",
        "我按总表核对，装配时间这次不清楚，排队时间75分钟。",
        "我按总表核对，装配时间只有局部数据，先报75分钟。",
        "其他项目的装配时间为75分钟。",
        "本人单独的装配时间是75分钟。",
    ],
)
def test_a_unique_dimension_does_not_establish_the_predicate(text):
    assert align(example(note=text)) is None


def test_no_approval_from_duplicate_label_unknown_owner_or_revoked_source():
    a, b, c = example()
    assert align((a, replace(b, label=a.label), c)) is None
    assert align((a, replace(b, ownership="待确认"), c)) is None
    assert align((a, replace(b, fact="B组项目：" + TIME), c)) is None
    with pytest.raises(ValueError):
        project((a, b, replace(c, fact=ITEMS + "撤回授权。")))
    assert align((a, b, replace(c, fact="装配时间为76分钟。"))) is None


def test_derived_readings_are_not_a_raw_percentage():
    ss = example(
        "本次验收，通过率至少90%，处理耗时最多3秒。",
        "通过率增幅为94%。",
        "处理耗时2秒。",
        ("团队",) * 3,
    )
    assert isinstance(project(ss), ClarifyingEvidence)
