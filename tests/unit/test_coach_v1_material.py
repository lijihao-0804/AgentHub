"""Offline wire-to-material checks. Only binding, storage and execution are replaced."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn
from apps.api.coach_material import render_material
from apps.api.coach_privacy import check_private_input
from apps.api.routes import coach
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_coach_grant import KEY, NOW, _signed

BASE = {"input_text": "这题怎么分析？", "client_token": "ab" * 16}


@pytest.mark.parametrize(
    "text",
    [
        "联系：learner+practice@example.invalid",
        "ｕｓｅｒ＠ｅｘａｍｐｌｅ．ｏｒｇ",
        "主体为aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa。",
        "X-Coach-Sub\u200bject: opaque",
        "prefix\u200buser_id=private",
        "conversation_id=private",
    ],
)
def test_page_identity_cannot_reach_material(text):
    page = {"chapter_excerpt": text}
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, page_context=page)
    with pytest.raises(AgentHubError) as error:
        check_private_input(BASE["input_text"], {"page_context": page})
    assert error.value.code == "COACH_PRIVATE_INPUT"


@pytest.mark.parametrize("text", ["a\x00b", " \u200b\ufeff", "\ud800"])
def test_unusable_input_is_rejected_before_hashing(text):
    for fields in (
        {"input_text": text},
        {"study_mode": "code", "practice_snapshot": text},
        {"page_context": {"title": text}},
    ):
        with pytest.raises(ValidationError):
            CoachTurn.model_validate(BASE | fields)


def test_problem_id_has_the_same_range_as_signed_progress():
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, page_context={"problem_id": 100_000_001})


def test_code_is_not_normalized_or_treated_as_page_metadata():
    code = '    assert parse("dev@example.invalid") == "ＡＢＣ"\n'
    turn = CoachTurn(**BASE, study_mode="code", practice_snapshot=code)
    check_private_input(turn.input_text, turn.evidence())
    material = render_material(turn.evidence())
    assert json.loads(material.splitlines()[-1]) == {"practice_snapshot": code}
    assert "dev@example.invalid" not in repr(turn)
    with pytest.raises(ValidationError) as error:
        CoachTurn(**BASE, practice_snapshot=code)
    assert "dev@example.invalid" not in str(error.value)


def test_corrupt_section_cannot_be_presented_as_a_valid_partial_snapshot():
    progress = {"problem_id": 146, "rounds": 0, "submits": 0, "ac_submits": 0}
    assert render_material({"learning_facts": {"progress": progress, "queue": {}}}) == ""


def test_hint_omits_automatic_solution_notes_without_altering_retry_evidence():
    page = {"problem_id": 146, "title": "LRU 缓存", "selected_text": "为什么是常数时间？"}
    supplied = {**page, "public_notes": "方法：SolutionMarker\n不变量：InvariantMarker"}
    evidence = CoachTurn(**BASE, study_mode="hint", page_context=supplied).evidence()
    assert json.loads(render_material(evidence).splitlines()[-1]) == {"page_context": page}
    assert evidence["page_context"] == supplied
    review = render_material({**evidence, "study_mode": "review"})
    assert json.loads(review.splitlines()[-1]) == {"page_context": supplied}


@pytest.fixture
def route(monkeypatch):
    monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", KEY)
    monkeypatch.setattr("apps.api.coach_grant.time.time", lambda: NOW)
    monkeypatch.setattr(coach, "get_db_session_factory", Mock())
    monkeypatch.setattr(coach, "CoachBindings", Mock(return_value=AsyncMock()))
    reserve, submit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coach, "reserve_request", reserve)
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    scope = dict(subject_id=uuid4(), conversation_id=uuid4(), client_token=BASE["client_token"])
    access = SimpleNamespace(subject_id=scope["subject_id"], agent_id=uuid4(), context=Mock())

    async def send(**fields):
        turn = CoachTurn.model_validate_json(json.dumps(BASE | fields))
        await coach.stream_turn(scope["conversation_id"], turn, Mock(), access)

    return SimpleNamespace(send=send, scope=scope, reserve=reserve, submit=submit)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secret",
    [
        "LEETCODE_SESSION=synthetic-session",
        "forge_session=synthetic-session",
        "csrftoken=synthetic-session",
        "Authorization: Bearer abc123",
        "ｆｏｒｇｅ＿ｓｅｓ\u200bｓｉｏｎ＝synthetic-session",
        "prefix\u200bforge_session=synthetic-session",
    ],
)
async def test_site_credentials_rejected_before_reserving_even_in_attachment_middle(route, secret):
    for fields in (
        {"input_text": secret},
        {"page_context": {"selected_text": secret}},
        {"study_mode": "code", "practice_snapshot": "\n" * 3900 + secret + "\n" * 3900},
    ):
        with pytest.raises(AgentHubError) as error:
            await route.send(**fields)
        assert error.value.code == "COACH_PRIVATE_INPUT" and secret not in str(error.value)
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_signed_matching_facts_reach_material_and_bind_retries(route):
    facts = {"progress": {"problem_id": 146, "rounds": 0, "submits": 0, "ac_submits": 0}}
    grant = _signed(route.scope, facts=facts).model_dump(exclude_none=True)
    page = {"problem_id": 146}
    for bad, target in (
        (grant, {"problem_id": 20}),
        (grant | {"signature": "0" * 64}, page),
        (_signed(route.scope, subject_id=str(uuid4())).model_dump(exclude_none=True), page),
    ):
        with pytest.raises(AgentHubError) as error:
            await route.send(learning_context=bad, page_context=target)
        assert error.value.code == "FORBIDDEN"
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()

    renewed = _signed(route.scope, facts=facts, expires_at=NOW + 60).model_dump(exclude_none=True)
    for envelope in (grant, renewed):
        await route.send(learning_context=envelope, page_context=page)
        material = route.submit.await_args.kwargs["material_text"]
        assert json.loads(material.splitlines()[-1]) == {
            "learning_facts": facts,
            "page_context": page,
        }
        assert all(
            envelope[k] not in material
            for k in ("subject_id", "conversation_id", "signature", "client_token")
        )
    await route.send(page_context=page)
    assert "learning_facts" not in route.submit.await_args.kwargs["material_text"]
    first, second, missing = (call.kwargs["digest"] for call in route.reserve.await_args_list)
    assert first == second != missing


@pytest.mark.parametrize(
    "payload",
    [
        {"presentation": None},
        {"presentation": 1},
        {"presentation": "teaching-v2"},
        {"presentation": {"kind": "lru_cache"}},
        {"teaching_view": {"v": 1, "kind": "lru_cache"}},
    ],
)
def test_request_advertises_a_catalog_never_a_selection(payload):
    with pytest.raises(ValidationError):
        CoachTurn(**BASE, **payload)


@pytest.mark.asyncio
async def test_rendering_capability_is_reserved_even_if_answer_is_text_only(route):
    text = "只要文字说明 LRU 的复杂度，别用图。"
    await route.send(input_text=text)
    for _ in range(2):
        await route.send(input_text=text, presentation="teaching-v1")
    prior, first, second = (c.kwargs["digest"] for c in route.reserve.await_args_list)
    assert prior == canonical_json_hash({"input_text": text, "evidence": {}})
    assert prior != first == second
    for call in route.submit.await_args_list:
        assert call.kwargs["input_text"] == text
        assert call.kwargs["material_text"] == ""
        assert not call.kwargs["presentation_choices"]


@pytest.mark.asyncio
async def test_opt_in_cannot_restore_a_withheld_alias_or_select_from_personal_facts(route):
    text = "我给LRU缓存起名「远山」。不要写出别名，请演示读写和淘汰过程。"
    page = {"problem_id": 146}
    await route.send(input_text=text, page_context=page, presentation="teaching-v1")
    sent = route.submit.await_args.kwargs
    assert "远山" not in sent["model_task"] and "LRU缓存" in sent["model_task"]
    assert sent["input_text"] == text and not sent["presentation_choices"]
    facts = {"progress": {"problem_id": 146, "rounds": 1, "submits": 1, "ac_submits": 0}}
    grant = _signed(route.scope, facts=facts).model_dump(exclude_none=True)
    await route.send(
        input_text="用图解演示 LRU 缓存读写和淘汰。",
        page_context=page,
        learning_context=grant,
        presentation="teaching-v1",
    )
    sent = route.submit.await_args.kwargs
    assert "learning_facts" in sent["material_text"]
    assert not sent["presentation_choices"]
