"""Multi-file selection with synthetic task descriptions only."""

import json

import pytest

from packages.core.project_material import (
    cited_probe,
    parse_material,
    select_evidence,
    selection_data,
    selection_task,
)


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("白桦项目", "雪松项目"),
        ("项目「海棠」", "项目「青竹」"),
        ("甲项目", "项目乙"),
        ("项目A", "B项目"),
        ("同一项目", "另一个项目"),
        ("", "其他项目"),
        ("项目甲版本V1", "项目甲版本V2"),
        ("项目甲", "项目乙更正为"),
    ],
)
def test_same_mechanism_never_overrides_distinct_project_or_version(one, two):
    bundle = f"【S5】团队：{one}实现消息重投。【S8】本人：{two}负责消息重投回归测试。ExcludedCanary"
    selected = select_evidence(parse_material(bundle))
    assert selected.related is None
    assert "ExcludedCanary" not in selection_data(selected)
    for choice in ("A", "B", "【S8】ExcludedCanary"):
        answer = cited_probe(selected, choice)
        assert answer.startswith("【S5】") and answer.count("【") == 1
        assert not any(t in answer for t in (one, two, "ExcludedCanary") if t)


@pytest.mark.parametrize(
    ("implementation", "check", "focus"),
    [
        ("白桦项目实现缓存回填", "我在白桦项目负责缓存回填测试", "缓存回填"),
        ("项目甲实现线程池", "甲项目只做线程池压测", "线程池"),
        ("项目「青竹」实现消息重投", "青竹项目验证消息重投去重", "重投"),
    ],
)
def test_matching_implementation_and_check_do_not_establish_individual_ownership(
    implementation, check, focus
):
    selected = select_evidence(
        parse_material(f"【S9】非本人：{implementation}。【S4】本人：{check}。")
    )
    for choice in ("A", "B", "【S1】你实现了" + implementation):
        answer = cited_probe(selected, choice)
        assert answer.startswith("【S9】【S4】") and focus in answer
        assert answer.count("？") == 1
        assert not any(
            s in answer for s in ("你负责", "你实现", "你主导", "项目", check, implementation)
        )


@pytest.mark.parametrize(
    "denial",
    [
        "更正，消息重投的实现跟我无关，我做的是告警复核。",
        "我没做消息重投，只负责告警核验。",
        "我只负责核对告警，未参与消息重投。",
        "我负责消息重投。口误，我只核对告警。",
        "团队决定消息重投方案，我只负责告警核对。",
    ],
)
def test_replacement_subject_beats_denied_subject_and_reaches_only_matching_check(denial):
    brief = f"【S8】本人：{denial}【S1】团队：实现了消息重投。【S2】团队：设计告警触发规则。"
    choice = select_evidence(parse_material(brief))
    assert [s.label for s in choice.sources] == ["S8", "S2"]
    packet = selection_data(choice)
    assert len(json.loads(packet)) == 2
    assert "重投" not in packet + selection_task(choice)
    for pick in ("A", "B", "旧项目的重投是谁做的？"):
        answer = cited_probe(choice, pick)
        assert "告警" in answer and "重投" not in answer


@pytest.mark.parametrize("denial", ["我未参与缓存回填。", "缓存回填与我无关。", "我没做缓存回填。"])
def test_denial_without_replacement_never_becomes_a_personal_implementation(denial):
    for other in ("", "【S9】团队：实现缓存回填。"):
        evidence = select_evidence(parse_material(f"【S6】本人：{denial}" + other))
        for variant in (0, 1):
            question = evidence.question(variant=variant)
            assert "你" not in question and "是否参与" not in question
            assert "实施" in question or "团队" in question


def test_an_ordinary_business_correction_is_not_a_spoken_retraction():
    fact = "负责消息重投时人工更正数据的回归测试。"
    evidence = select_evidence(parse_material(f"【S2】本人：{fact}"))
    assert json.loads(selection_data(evidence))["fact"] == fact
    assert "重投" in evidence.question()


@pytest.mark.parametrize("first", ["我负责消息重投", "我只负责消息重投"])
def test_later_denial_of_the_same_task_cannot_be_trimmed_away(first):
    evidence = select_evidence(parse_material(f"【S1】本人：{first}，其实我并未参与消息重投。"))
    assert "未参与" in selection_data(evidence)
    assert "分工" in evidence.question()
