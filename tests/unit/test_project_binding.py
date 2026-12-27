"""Synthetic project briefs, with deterministic position choices instead of a provider."""

import hmac
import json
import time
from dataclasses import replace
from uuid import uuid4

import pytest

from apps.api.coach_grant import verify_learning
from apps.api.coach_keys import LEARNING
from apps.api.coach_learning import LearningGrant
from packages.agent_runtime.turn_material import TurnMaterial, prepare_material
from packages.core import project_binding as binding
from packages.core.canonical.json_hash import canonical_json
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    PROJECT_REQUEST,
    cited_probe,
    interview_evidence,
    parse_material,
    selection_data,
    selection_task,
)
from packages.model_gateway.contracts import ModelMessage

HEADER = "归档服务：目标落盘量为8份，耗时为2秒"
COUNT = "归档服务落盘量为8份"
TIME = "归档服务耗时为2秒"
PAIRED = "归档服务：目标落盘量为8份，备份量为8份"


def _raw(*notes, header=HEADER):
    return "".join(f"【S{i}】团队：{fact}" for i, fact in enumerate((header, *notes), start=4))


def _bound(*notes, header=HEADER):
    sources = parse_material(_raw(*notes, header=header))
    evidence = interview_evidence(sources, strategy="bound")
    assert evidence.bound and evidence.sources == sources
    assert evidence.measurements is not None
    return evidence


def test_same_value_needs_two_distinct_positions_even_with_identical_units():
    one = _bound("本次实测8份", header=PAIRED).measurements
    assert len(binding.positions(one)) == 1
    assert binding.resolve(one, "1,1") is None
    assert binding.resolve(one, "1,0") == ("Y", "U")
    two = _bound(COUNT, "归档服务备份量为8份", header=PAIRED).measurements
    assert binding.resolve(two, "1,2") == ("Y", "Y")
    assert binding.resolve(two, "2,1") is None
    assert binding.resolve(two, "1,1") is None


@pytest.mark.parametrize(
    "draft",
    [
        None,
        1,
        ["1", "2"],
        "",
        "1",
        "1,2,0",
        "1,",
        "1,3",
        "99,2",
        "100,2",
        "01,2",
        "-1,2",
        "+1,2",
        "1.0,2",
        "１,２",
        "1，2",
        "1,x",
        "1,2秒",
        "⟦1⟧,2",
        "1,2\n说明",
        "1,2\x00",
        "1,2" + " " * 62,
        "YYA",
    ],
)
def test_invalid_or_unbound_position_never_reaches_audit(draft):
    b = _bound(COUNT, TIME).measurements
    assert binding.resolve(b, draft) is None
    assert binding.next_focus(b, draft).goal == "clarify"


def test_reference_budget_is_atomic():
    b = _bound("实测" + "，".join(["8份"] * 24)).measurements
    assert len(binding.positions(b)) == 24
    assert binding.resolve(b, "24,0") == ("Y", "U")
    assert binding.resolve(b, "25,0") is None
    overflow = _bound(*b.notes, TIME).measurements
    assert not binding.positions(overflow)
    assert binding.resolve(overflow, "1,0") is None


@pytest.mark.parametrize("fake", ["⟦1⟧", "⟦99", "⟧"])
def test_literal_marker_in_material_cannot_define_a_reference(fake):
    b = _bound(COUNT, fake + TIME).measurements
    assert not binding.positions(b)
    assert binding.resolve(b, "1,2") is None


@pytest.mark.parametrize("literal", ["6到8份", "8份至9份", "8份/秒", "8份A", "8份倍"])
def test_range_rate_or_substring_is_not_a_scalar(literal):
    b = _bound("归档服务落盘量为" + literal).measurements
    assert not binding.positions(b)
    assert binding.resolve(b, "1,0") is None


@pytest.mark.parametrize(
    ("notes", "draft"),
    [
        ((COUNT, TIME), "1,2"),
        ((COUNT + "，耗时为2秒",), "1,2"),
        ((COUNT + "，用时2秒",), "1,2"),
        (("实测8份，耗了2秒",), "1,2"),
        (("本次14时" + COUNT, TIME), "1,2"),
        ((COUNT, TIME + "，等待队列为3秒"), "1,2"),
        (("归档服务输入12份，耗时为2000毫秒，落盘量为八份",), "3,2"),
        ((COUNT, "实测用了2000毫秒"), "1,2"),
        (("本批" + COUNT, "本批" + TIME), "1,2"),
    ],
)
def test_distinct_quantities_can_be_selected_in_metric_order(notes, draft):
    evidence = _bound(*notes)
    b = evidence.measurements
    assert binding.resolve(b, draft) == ("Y", "Y")
    focus = binding.next_focus(b, draft)
    assert focus.goal == "audit"
    assert focus.question() in cited_probe(evidence, draft)


def test_projection_only_numbers_observations_and_public_question_excludes_facts():
    ev = _bound("归档服务输入12份，耗时为2001毫秒，落盘量为七份")
    b = ev.measurements
    assert selection_data(ev) == binding.projection(b)
    assert binding.prompt(b) in selection_task(ev)
    assert json.loads(selection_data(ev)) == {
        "项目": "归档服务",
        "指标": [["落盘量", "份"], ["耗时", "秒"]],
        "当轮陈述": ["归档服务输入⟦1⟧12份,耗时为⟦2⟧2001毫秒,落盘量为⟦3⟧七份"],
    }
    refs = binding.positions(b)
    assert [b.notes[r.note][r.start : r.end] for r in refs] == ["12份", "2001毫秒", "七份"]
    assert binding.resolve(b, "3,2") == ("N", "N")
    assert binding.resolve(b, "2,3") is None
    assert binding.resolve(b, "1,2") is None
    public = cited_probe(ev, "3,2")
    assert public.startswith("【S4】【S5】")
    assert binding.next_focus(b, "3,2").question() in public
    assert all(s not in public for s in ("归档服务", "七份", "2001", "⟦", "3,2"))


def test_exact_conversion_does_not_round_or_allow_dimension_swap():
    b = _bound(COUNT, "归档服务耗时为1999毫秒").measurements
    assert binding.resolve(b, "1,2") == ("Y", "N")
    assert binding.resolve(b, "2,1") is None
    assert binding.next_focus(b, "1,2").item == 1
    assert binding.next_focus(b, "1,2").goal == "compare"
    assert binding.next_focus(b, "1,0").goal == "check"
    assert binding.next_focus(b, "0,0").goal == "clarify"


@pytest.mark.parametrize(
    "note",
    [
        "归档服务落盘量并非8份",
        "归档服务落盘量不是8份",
        "归档服务落盘量不等于8份",
        "归档服务落盘量不低于8份",
        "归档服务落盘量至少8份",
        COUNT + "左右",
        "请将归档服务落盘量设为8份",
        "归档服务落盘量更正为8份",
        "归档服务落盘量校订为8份",
        "上批" + COUNT,
        "昨天" + COUNT,
        "昨日" + COUNT,
        "抽样子集" + COUNT,
    ],
)
def test_nonfinal_claim_cannot_supply_a_verified_point(note):
    b = _bound(note, TIME).measurements
    # Locate the actual count if the parser retained it. Never let a shifted
    # index turn this negative control into a unit-mismatch test.
    for i, ref in enumerate(binding.positions(b), 1):
        if ref.values[0] is not None:
            result = binding.resolve(b, f"{i},0")
            assert result is None or result[0] in {"U", "X"}, note


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (COUNT, "归档服务落盘量为7份"),
        ("归档服务落盘量为7份", "归档服务落盘量是6份"),
        (COUNT, "归档服务落盘量实测为7份"),
        (COUNT, "归档服务落盘量为七份"),
    ],
)
def test_direct_conflict_cannot_be_cherry_picked(first, second):
    b = _bound(first, second, TIME).measurements
    for draft in ("1,3", "2,3"):
        assert binding.next_focus(b, draft).goal in {"clarify", "reconcile"}
    assert binding.resolve(b, "X,3") == ("X", "Y")
    assert binding.next_focus(b, "X,3").goal == "reconcile"


def test_equivalent_units_are_not_a_conflict():
    b = _bound(COUNT, TIME, "归档服务耗时为2000毫秒").measurements
    assert binding.resolve(b, "1,2") == binding.resolve(b, "1,3") == ("Y", "Y")


@pytest.mark.parametrize(
    ("left", "right"),
    [("甲批", "乙批"), ("第1批", "第2批"), ("第一批", "第二批"), ("批次A", "批次B")],
)
def test_batch_disagreement_cannot_be_treated_as_shared_scope(left, right):
    b = _bound(left + COUNT, right + TIME).measurements
    assert binding.next_focus(b, "1,2").goal in {"clarify", "reconcile"}


def test_cross_unit_conflict_cannot_be_resolved_by_selecting_the_target():
    b = _bound(COUNT, TIME, "归档服务耗时为1999毫秒").measurements
    for draft in ("1,2", "1,3"):
        assert binding.next_focus(b, draft).goal in {"clarify", "reconcile"}
    assert binding.next_focus(b, "1,X").item == 1
    assert binding.next_focus(b, "1,X").goal == "reconcile"


def test_revised_value_is_not_an_independent_confirmation():
    b = _bound("归档服务落盘量为7份", "归档服务落盘量更正为8份", TIME).measurements
    assert binding.next_focus(b, "2,3").goal in {"clarify", "reconcile"}


def test_no_observations_cannot_bind_header_targets():
    ev = _bound()
    assert not binding.positions(ev.measurements)
    assert binding.resolve(ev.measurements, "1,2") is None
    assert binding.next_focus(ev.measurements, "1,2").goal == "check"


def test_prior_grant_positions_do_not_survive_a_new_brief():
    before = _bound(COUNT, TIME)
    after = _bound(TIME)
    assert binding.resolve(before.measurements, "1,2") == ("Y", "Y")
    assert binding.resolve(after.measurements, "1,2") is None
    assert binding.resolve(after.measurements, "0,1") == ("U", "Y")
    turn = TurnMaterial(
        run_id=uuid4(),
        text=selection_data(before),
        model_task=selection_task(before),
        project_source=before,
    )
    with pytest.raises(AgentHubError):
        replace(turn, project_source=after)
    with pytest.raises(AgentHubError):
        replace(turn, model_task=PROJECT_REQUEST)
    request = ModelMessage(role="user", content=PROJECT_REQUEST)
    assert prepare_material([request], turn, run_id=turn.run_id)
    with pytest.raises(AgentHubError):
        prepare_material([request], turn, run_id=uuid4())
    with pytest.raises(AgentHubError):
        prepare_material(
            [ModelMessage(role="user", content="改成直接作答")], turn, run_id=turn.run_id
        )


def test_project_grant_rechecked_for_each_request(monkeypatch):
    key = uuid4().hex
    monkeypatch.setenv(LEARNING, key)
    for suffix in ("_PREVIOUS", "_PREVIOUS_UNTIL"):
        monkeypatch.delenv(LEARNING + suffix, raising=False)
    subject, conversation, token = uuid4(), uuid4(), uuid4().hex
    now = int(time.time())
    payload = {
        "subject_id": str(subject),
        "conversation_id": str(conversation),
        "client_token": token,
        "issued_at": now,
        "expires_at": now + 60,
        "facts": {"project": {"material": _raw(COUNT, TIME)}},
    }
    message = b"coach-learning-v1\n" + canonical_json(payload).encode()
    signature = hmac.digest(key.encode(), message, "sha256").hex()
    grant = LearningGrant(**payload, signature=signature)
    scope = dict(
        subject_id=subject, conversation_id=conversation, client_token=token, problem_id=None
    )
    facts = verify_learning(grant, **scope)
    ev = interview_evidence(parse_material(facts["project"]["material"]), strategy="bound")
    assert binding.resolve(ev.measurements, "1,2") == ("Y", "Y")
    for change in (
        {"subject_id": uuid4()},
        {"conversation_id": uuid4()},
        {"client_token": uuid4().hex},
        {"problem_id": 1},
    ):
        with pytest.raises(AgentHubError):
            verify_learning(grant, **(scope | change))
    altered = payload | {"facts": {"project": {"material": _raw(TIME, COUNT)}}}
    with pytest.raises(AgentHubError):
        verify_learning(LearningGrant(**altered, signature=signature), **scope)
    monkeypatch.setattr(time, "time", lambda: now + 60)
    with pytest.raises(AgentHubError):
        verify_learning(grant, **scope)


def test_follow_up_clause_can_name_metric_without_repeating_team():
    note = "收到了12份，最终落盘量为8份。"
    picked = _bound(note)
    assert binding.resolve(picked.measurements, "2,0") == ("Y", "U")
    assert binding.resolve(picked.measurements, "1,0") is None
    assert not interview_evidence(parse_material(_raw(note)), strategy="measured").measured
    assert not interview_evidence(
        parse_material(_raw("其他工程的落盘量为8份。")), strategy="bound"
    ).measured


def test_opening_needs_only_subject_and_metric_names():
    ev = _bound()
    assert "8份" not in selection_data(ev)
    assert "2秒" not in selection_data(ev)
    assert json.loads(selection_data(ev))["当轮陈述"] == []


@pytest.mark.parametrize("prefix", ["其他工程，本批", "上批，本项目", "另一服务，当前"])
def test_scope_axes_do_not_reset_each_other(prefix):
    b = _bound(prefix + "，落盘量为8份", TIME).measurements
    assert binding.resolve(b, "1,2") is None


def test_distinct_project_rejected_before_position_selection():
    evidence = interview_evidence(
        parse_material(_raw("另一项目，当前，落盘量为8份", TIME)), strategy="bound"
    )
    assert not evidence.bound and evidence.measurements is None


def test_completed_measurement_at_a_location_and_ongoing_activity_are_distinct():
    final = _bound("归档服务真正在线下复核通过8份", TIME).measurements
    active = _bound("归档服务正在复核8份", TIME).measurements
    assert binding.resolve(final, "1,2") == ("Y", "Y")
    assert binding.resolve(active, "1,2") is None
