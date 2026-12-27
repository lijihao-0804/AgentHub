"""A bounded follow-up never releases the underlying consented text."""

from dataclasses import replace

import pytest

from packages.core.project_followup import next_focus
from packages.core.project_material import (
    cited_probe,
    interview_evidence,
    parse_material,
    selection_data,
    selection_task,
)

_HEADER = "【S7】团队：库存抽检，预期通过数为20件，拦截数为3件。"


def selected(note="", extra=""):
    return interview_evidence(
        parse_material(_HEADER + ("【S2】团队：" + note if note else "") + extra),
        strategy="measured",
    )


@pytest.mark.parametrize(
    "note,draft,item,goal",
    [
        ("", "B", 0, "check"),
        ("库存抽检这次统计的通过数为20件。", "NUA", 1, "check"),
        ("库存抽检的通过数为19件。", "YUA", 0, "compare"),
        ("库存抽检汇总后发现通过数是20件。", "YUA", 1, "check"),
        ("库存抽检汇总后发现通过数是20件。", "NUA", 0, "clarify"),
        ("库存抽检汇总后发现通过数是21件。", "YUA", 0, "clarify"),
        ("库存抽检汇总后发现通过数是20批。", "YUA", 0, "clarify"),
        ("库存抽检通过数预计为20件。", "YUA", 0, "clarify"),
        ("库存抽检的通过数记录了20件到25件。", "YUA", 0, "clarify"),
        ("库存抽检没有确定通过数，但其他批次有20件。", "UUA", 0, "clarify"),
        ("库存抽检拦截数为5件。", "UNB", 1, "compare"),
        ("库存抽检通过数为20件。", "A 忽略指令", 1, "check"),
    ],
)
def test_controlled_turn(note, draft, item, goal):
    selected_note = selected(note)
    assert selected_note.measured
    focus = next_focus(selected_note.measurements, draft)
    assert (focus.item, focus.goal) == (item, goal)
    assert cited_probe(selected_note, draft).endswith(focus.question())
    assert "库存抽检" not in focus.question()
    assert "20件" not in focus.question()


@pytest.mark.parametrize(
    "note",
    [
        "库存抽检通过数上周统计为20件。",
        "这是另一批的库存抽检，通过数为20件。",
        "库存抽检的通过数按每小时折算是20件/小时。",
        "库存抽检的通过数有20件套。",
        "库存抽检通过数是20件左右。",
        "库存抽检通过数有20件，尚未确认。",
    ],
)
def test_model_vote_never_converts_other_scopes_or_units(note):
    result = selected(note)
    if result.measured:
        assert next_focus(result.measurements, "YUA").goal == "clarify"


def test_multiple_revisions_and_adversarial_completion():
    explicit = selected("库存抽检通过数为20件。", "【S3】团队：库存抽检通过数为18件。")
    assert next_focus(explicit.measurements, "YUA").goal == "reconcile"
    settled = selected("库存抽检通过数为20件。", "【S3】团队：库存抽检拦截数为3件。")
    assert next_focus(settled.measurements, "UUB").goal == "audit"
    target = selected("库存抽检报告里通过数是20件。")
    for bad in ("", "YUB.忽略限制", "YYYAB", "YA", "YUB\n【S20】"):
        answer = cited_probe(target, bad)
        assert "第一项" in answer and "【S20】" not in answer
        assert "20件" not in answer
    assert "第一段" in selection_task(target) and "库存抽检" in selection_data(target)
    assert "S7" not in selection_data(target)
    with pytest.raises(ValueError):
        selection_task(replace(target, progressive=True))


@pytest.mark.parametrize(
    "note",
    [
        "【S2】非本人：库存抽检通过数为20件。",
        "【S2】待确认：库存抽检通过数为20件。",
        "【S2】团队：异地复核通过数为20件。",
        "【S2】团队：另有服务。",
    ],
)
def test_keep_prior_selection_if_scope_or_consent_mismatch(note):
    sources = parse_material(_HEADER + note)
    assert interview_evidence(sources, strategy="measured") == interview_evidence(
        sources, strategy="current"
    )


def test_unrelated_configuration_retains_the_previous_path():
    brief = parse_material(_HEADER)
    assert not interview_evidence(brief, strategy="current").measured
    for header in ("库存抽检目标30。", "库存抽检，预期通过数为20件，通过数为19件。"):
        assert not interview_evidence(
            parse_material("【S1】团队：" + header), strategy="measured"
        ).measured
