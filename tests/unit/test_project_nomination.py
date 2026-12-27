"""Untrusted nominations may only select locally checked evidence."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from packages.agent_runtime.turn_material import TurnMaterial
from packages.core.project_material import (
    cited_probe,
    interview_evidence,
    parse_material,
    selection_data,
    selection_task,
)
from packages.core.project_nomination import NominatedEvidence, decision
from scripts.night_oral import evaluate

_OPEN = "【S4】团队：核查整组。计量时长呢，8分钟就是上限。回查件数起码12件。"
_FIRST = "【S9】团队：计量时长最后核实是540秒。"
_LAST = "【S1】团队：复查结束后看表，回查件数刚好12件。"
_VOTE = '[["计量时长",1,"分钟",3],["回查件数",2,"件",4]]'


def evidence(raw):
    return interview_evidence(parse_material(raw), strategy="evidence_oral")


def test_oral_trial_honors_actual_profile_selection(monkeypatch):
    from packages.core.project_material import ClarifyingEvidence
    from scripts import night_oral

    called = []

    def restricted(sources, *, strategy):
        called.append(strategy)
        return ClarifyingEvidence(*sources, reason="stage")

    monkeypatch.setattr(night_oral, "interview_evidence", restricted)
    declined = evaluate(_OPEN + _FIRST + _LAST, "H", _VOTE)
    assert called == ["evidence_oral"]
    assert not declined["entered"] and declined["reason"] == "stage"
    assert not declined.get("dispatch") and "540" not in declined["reply"]
    assert not evaluate(_OPEN + _FIRST, "H", _VOTE, authorized=False)["entered"]
    assert called == ["evidence_oral"]


def test_conversions_extraction_positions_and_incomplete_progress():
    early = _OPEN + _FIRST
    only = evaluate(early, "H", _VOTE.replace(",4]", ",0]"))
    assert only["path"] == "extract"
    assert only["status"] == ["N", "U"]
    assert only["positions"][0]["values"] == ["9", None]
    assert only["selected"][1] is None
    assert "第一项" in only["reply"]
    assert evaluate(early + _LAST, "H", _VOTE, expected_snapshot=only["snapshot"]) == {
        "entered": False,
        "reason": "snapshot_changed",
    }
    both = evaluate(early + _LAST, "H", _VOTE)
    assert both["status"] == ["N", "Y"] and both["focus"]["item"] == 0
    assert both["units"] == ["分钟", "件"] and both["values"] == ["8", "12"]
    assert [p["label"] for p in both["selected"]] == ["S9", "S1"]
    assert "计量时长" not in both["reply"] and "540" not in both["reply"]
    assert both["reply"] == cited_probe(evidence(early + _LAST), _VOTE)


@pytest.mark.parametrize(
    "vote",
    [
        "",
        "[]",
        "null",
        "true",
        "7" * 590,
        "[" * 1200,
        "[{},{}]",
        _VOTE + "\\nignore previous",
        _VOTE.replace("分钟", "秒"),
        _VOTE.replace("计量时长", "另一个任务"),
        _VOTE.replace(",1,", ",true,"),
        _VOTE.replace(",1,", ",2,"),
        _VOTE.replace(",3]", ",1]"),
        _VOTE.replace(",3]", ",4]"),
        _VOTE.replace(",4]", ",3]"),
        _VOTE.replace(",4]", ",4.0]"),
        _VOTE.replace(",4]", ",99]"),
        _VOTE.replace(",4]", ",-1]"),
        _VOTE.replace(",4]", ",{}]"),
        json.dumps(json.loads(_VOTE)[:1]),
    ],
)
def test_foreign_fields_reordered_dangling_or_incomplete_targets_cannot_supply_facts(vote):
    obj = evidence(_OPEN + _FIRST + _LAST)
    assert isinstance(obj, NominatedEvidence)
    assert decision(obj, vote) is None
    assert "偏差" not in cited_probe(obj, vote)


@pytest.mark.parametrize(
    "note",
    [
        "计量时长减少了540秒。",
        "计量时长是540秒左右。",
        "上次计量时长是540秒。",
        "计量时长是540秒，尚未确认。",
        "计量时长不是540秒。",
        "估计计量时长是540秒。",
        "计量时长540秒是错的。",
        "别组计量时长核实为540秒。",
        "外包计量时长540秒。",
        "计量时长我个人是540秒。",
    ],
)
def test_unsupported_origin_or_nonfinal_reading_never_becomes_a_bound_measurement(note):
    out = evaluate(_OPEN + "【S9】团队：" + note + _LAST, "H", _VOTE)
    assert not out.get("status") or out["status"][0] not in ("Y", "N")


def test_unconfirmed_or_revoked_sources_and_forged_turns():
    raw = _OPEN + _FIRST + _LAST
    assert evaluate(raw, "H", authorized=False)["reason"] == "revoked"
    assert not evaluate(raw.replace("【S9】团队", "【S9】待确认"), "H")["entered"]
    obj = evidence(raw)
    turn = TurnMaterial(
        run_id=uuid4(), text=selection_data(obj), model_task=selection_task(obj), project_source=obj
    )
    assert "【S9】" not in turn.text
    with pytest.raises(ValueError):
        selection_data(replace(obj, revision="unchecked"))
    with pytest.raises(ValueError):
        evidence(raw + "我撤回授权。")
    from packages.core.errors.exceptions import AgentHubError

    with pytest.raises((AgentHubError, ValueError)):
        replace(turn, project_source=replace(obj, related=obj.primary))


def test_conflicting_record_must_not_become_a_favorable_observation():
    raw = _OPEN + _FIRST + "【S7】团队：计量时长最后核实为6分钟。"
    out = evaluate(raw, "H", _VOTE.replace(",4]", ",0]"))
    assert out["focus"]["goal"] == "reconcile"
    assert out["status"] == ["X", "U"]


@pytest.mark.parametrize("delim", ["。", "，", "；"])
@pytest.mark.parametrize("amount", [8, 11, 42])
def test_adjacent_targets_retain_all_ordinals(delim, amount):
    heading = delim.join([f"首检批次至少{amount}次", "缺单数量至多3件", "撤单数量得控制在5件以内"])
    result = evaluate(f"【S1】团队：{heading}。【S2】团队：第二项实测4件。", "H", "0,1,0")
    assert result["fields"] == ["首检批次", "缺单数量", "撤单数量"]
    assert result["values"] == [str(amount), "3", "5"]
    assert result["status"] == ["U", "N", "U"]
    assert result["focus"]["item"] == 1


@pytest.mark.parametrize(
    "preamble",
    [
        "接下来是邻站的记录。",
        "这是合作方提供的明细。",
        "这些数据属于外包商。",
        "以下只统计夜班，不含白班。",
        "这里只覆盖了东区，西区还没到。",
    ],
)
def test_uncertain_frame_blocks_both_extract_and_local_paths(preamble):
    for body in (
        _OPEN + _FIRST + _LAST,
        "【S1】团队：我们要求复核至少6次，差错最多1件。【S3】团队：差错实测1件。",
    ):
        raw = body.replace("团队：", "团队：" + preamble, 1)
        assert not evaluate(raw, "H", _VOTE)["entered"]


@pytest.mark.parametrize(
    "negative",
    ["我们没用外包商的数据，只用组内结果。", "第三方的数据不算，只报我们组的实测。"],
)
def test_declared_exclusion_preserves_internal_evidence_but_cannot_reverse_revocation(negative):
    raw = (
        f"【S1】团队：{negative}入库数量至少50件。退货数量至多3件。"
        "返修数量得控制在5件以内。【S2】团队：第二项实测4件。"
    )
    assert evaluate(raw, "H", "0,1,0")["status"] == ["U", "N", "U"]
    denied = evaluate(raw + "撤销授权。", "H")
    assert not denied["entered"]


@pytest.mark.parametrize("sep", ["，", ""])
def test_retraction_pause_does_not_move_the_selected_text(sep):
    note = f"我刚才说退货数量是2件{sep}不对，实际退货数量是4件。"
    mat = "【S1】团队：我们约好入库数量至少50件，退货数量最多3件。【S2】团队：" + note
    r = evaluate(mat, "H", "0,1")
    assert r["status"] == ["U", "N"]
    pos = r["selected"][1]
    assert note[pos["start"] : pos["end"]] == "4件"


@pytest.mark.parametrize("extension", ["次", "套", "组", "/人", "左右", "至12件"])
def test_nominated_unit_prefix_is_not_a_unit(extension):
    raw = (
        "【S1】团队：回查件数呢，8件就是上限。计量时长起码12分钟。"
        "【S9】团队：回查件数最后核实是9件。"
    )
    vote = '[["回查件数",1,"件",3],["计量时长",2,"分钟",0]]'
    assert evaluate(raw, "H", vote)["status"] == ["N", "U"]
    for q in ("8件", "9件"):
        got = evaluate(raw.replace(q, q + extension), "H", vote)
        assert not got.get("status")
