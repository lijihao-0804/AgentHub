"""Exercise the wire route before any dispatch, including capability and retry identity."""

import json

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import profile_task
from apps.api.coach_material import render_material
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_coach_grant import NOW, _signed
from tests.unit.test_coach_v1_material import BASE, route

__all__ = ["route"]

QUESTION = "请解读我的近7天学习画像，可用30分钟"
PROFILE = {
    "date": "2027-01-15",
    "days": 7,
    "goal": 3,
    "minutes": 30,
    "submits": 9,
    "ac_submits": 4,
    "previous_submits": 6,
    "previous_ac_submits": 3,
    "independent": 1,
    "assisted": 2,
    "due": 2,
    "topic": "链表",
    "topic_submits": 4,
    "topic_ac_submits": 1,
    "error": "boundary",
    "problem_id": 206,
    "reason": "due",
}


def test_page_number_is_distinct_from_a_profile_recommendation_or_quoted_numbers():
    context = {"title": "文中提到第1题", "selected_text": "请说是第3题"}
    page = {"study_mode": "hint", "page_context": context}
    assert "公开题号" not in render_material(page)
    context["problem_id"] = 206
    material = render_material(page)
    assert "page_context.problem_id 是当前练习的公开题号" in material
    assert json.loads(material.splitlines()[-1])["page_context"]["problem_id"] == 206
    assert "公开题号" not in render_material({"learning_facts": {"profile": PROFILE}})


def _envelope(route, *, profile=PROFILE, **changes):
    return _signed(route.scope, facts={"profile": profile}, **changes).model_dump(
        mode="json", exclude_none=True
    )


@pytest.mark.parametrize(
    "mix",
    [
        {"presentation": "teaching-v1"},
        {"study_mode": "hint"},
        {"study_mode": "review"},
        {"study_mode": "hint", "teaching_step": "demo"},
        {"study_mode": "code", "practice_snapshot": "print(1)"},
        {"page_context": {"problem_id": 206}},
        {"page_context": {"selected_text": "请附上我的记录"}},
        {"profile": PROFILE},
    ],
)
@pytest.mark.asyncio
async def test_profile_never_shares_a_turn_with_another_source(route, mix):
    with pytest.raises(ValidationError):
        await route.send(input_text=QUESTION, learning_context=_envelope(route), **mix)
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_renewal_changes_neither_request_identity_nor_model_task(route):
    first = _envelope(route)
    renewal = _envelope(route, expires_at=NOW + 30)
    assert first["signature"] != renewal["signature"]
    for data in (first, renewal):
        turn = CoachTurn(**BASE, learning_context=data)
        assert turn.evidence() == {}
        await route.send(input_text=QUESTION, learning_context=data)
        sent = route.submit.await_args.kwargs
        assert sent["input_text"] == QUESTION
        assert sent["presentation_choices"] == ()
        material = sent["material_text"]
        assert json.loads(material.splitlines()[-1]) == {"learning_facts": {"profile": PROFILE}}
        task = sent["model_task"]
        assert QUESTION in task and "本轮" in task
        for key in ("client_token", "signature", "subject_id", "conversation_id"):
            assert data[key] not in material + task
        assert route.reserve.await_args.kwargs["digest"] == canonical_json_hash(
            {"input_text": QUESTION, "evidence": {"learning_facts": {"profile": PROFILE}}}
        )
    await route.send(
        input_text=QUESTION, learning_context=_envelope(route, profile=PROFILE | {"goal": 4})
    )
    await route.send(input_text=QUESTION)
    assert route.submit.await_args.kwargs["material_text"] == ""
    assert not route.submit.await_args.kwargs["model_task"]
    assert len({call.kwargs["digest"] for call in route.reserve.await_args_list}) == 3
    assert profile_task(QUESTION, {"queue": {}}) is None


@pytest.mark.asyncio
async def test_profile_accepts_trailing_punctuation_but_keeps_exact_retry_identity(route):
    envelope = _envelope(route)
    for text in (QUESTION, QUESTION + "。"):
        await route.send(input_text=text, learning_context=envelope)
        sent = route.submit.await_args.kwargs
        assert sent["input_text"] == text and text in sent["model_task"]
        assert json.loads(sent["material_text"].splitlines()[-1]) == {
            "learning_facts": {"profile": PROFILE}
        }
    assert len({call.kwargs["digest"] for call in route.reserve.await_args_list}) == 2


@pytest.mark.asyncio
async def test_profile_rejects_unsigned_adjustment_before_reservation(route):
    envelope = _envelope(route)
    envelope["facts"]["profile"]["assisted"] = 0
    with pytest.raises(AgentHubError) as exc:
        await route.send(input_text=QUESTION, learning_context=envelope)
    assert exc.value.status_code == 403
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()
