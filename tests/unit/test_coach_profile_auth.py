"""Verify profile grants using the site's independent coach-learning-v1 encoding."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.coach_grant import verify_learning
from apps.api.coach_input import CoachTurn
from tests.unit.test_coach_grant import NOW, _assert_denied, _signature, _signed, scope

__all__ = ["scope"]

PROFILE = {
    "date": "2026-12-22",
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
FACTS = {"profile": PROFILE}


@pytest.fixture
def profile_scope(scope):
    # The recommendation is a signed fact, never a page binding.
    return scope | {"problem_id": None}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("date", "2026-12-21"),
        ("days", 30),
        ("goal", 0),
        ("minutes", 0),
        ("submits", 10),
        ("ac_submits", 5),
        ("previous_submits", 7),
        ("previous_ac_submits", 4),
        ("independent", 10),
        ("assisted", 0),
        ("due", 1),
        ("topic", "AI算子与Agent手撕"),
        ("topic_submits", 5),
        ("topic_ac_submits", 2),
        ("error", "logic"),
        ("problem_id", 146),
        ("reason", "weak"),
    ],
)
def test_each_profile_value_is_signed_even_when_the_change_is_legal(profile_scope, field, value):
    original = _signed(profile_scope, facts=FACTS)
    facts = {"profile": PROFILE | {field: value}}
    changed = _signed(profile_scope, facts=facts)
    # A fresh signature must work; schema rejection alone cannot prove integrity.
    assert verify_learning(changed, **profile_scope) == facts
    assert changed.signature != original.signature
    _assert_denied(changed.model_copy(update={"signature": original.signature}), profile_scope)


@pytest.mark.parametrize("recommend", [True, False])
def test_renewal_returns_exact_facts_without_grant_or_extra_nulls(profile_scope, recommend):
    profile = PROFILE.copy()
    if not recommend:
        profile.pop("problem_id")
        profile.update(reason="none", due=0, days=1)
    facts = {"profile": profile}
    old = _signed(profile_scope, facts=facts, issued_at=NOW - 89, expires_at=NOW + 1)
    renewed = _signed(profile_scope, facts=facts, issued_at=NOW + 5, expires_at=NOW + 95)
    assert old.signature != renewed.signature
    assert (
        verify_learning(old, **profile_scope) == verify_learning(renewed, **profile_scope) == facts
    )


@pytest.mark.parametrize("field", ["subject_id", "conversation_id", "client_token"])
def test_scope_must_match_both_signature_and_current_request(profile_scope, field):
    original = _signed(profile_scope, facts=FACTS)
    other = profile_scope | {field: uuid4().hex if field == "client_token" else uuid4()}
    _assert_denied(original, other)
    # Even when the request now matches the edited envelope, its old signature must fail.
    moved = _signed(other, facts=FACTS)
    assert verify_learning(moved, **other) == FACTS
    _assert_denied(moved.model_copy(update={"signature": original.signature}), other)


@pytest.mark.parametrize("problem_id", [206, 146])
def test_page_problem_denied_even_if_it_matches_recommendation(profile_scope, problem_id):
    grant = _signed(profile_scope, facts=FACTS)
    assert verify_learning(grant, **profile_scope) == FACTS
    _assert_denied(grant, profile_scope | {"problem_id": problem_id})


@pytest.mark.parametrize("page", [{"problem_id": 206}, {"title": "反转链表"}])
def test_coach_turn_rejects_even_a_page_without_a_problem_number(profile_scope, page):
    body = {
        "input_text": "请解读最近七天的学习摘要。",
        "client_token": profile_scope["client_token"],
        "learning_context": _signed(profile_scope, facts=FACTS).model_dump(exclude_none=True),
    }
    turn = CoachTurn.model_validate(body)
    assert turn.study_mode == "auto" and turn.page_context is None
    assert verify_learning(turn.learning_context, **profile_scope) == FACTS
    with pytest.raises(ValidationError):
        CoachTurn.model_validate(body | {"page_context": page})


@pytest.mark.parametrize(("issued", "expires"), [(-90, 0), (-90, -1), (6, 96)])
def test_signed_expiry_and_future_skew_are_enforced(profile_scope, issued, expires):
    grant = _signed(profile_scope, facts=FACTS, issued_at=NOW + issued, expires_at=NOW + expires)
    _assert_denied(grant, profile_scope)


@pytest.mark.parametrize(("issued", "expires"), [(0, 91), (1, 1), (2, 1)])
def test_invalid_lifetime_denied_even_after_bypassing_wire_checks(profile_scope, issued, expires):
    grant = _signed(profile_scope, facts=FACTS).model_copy(
        update={"issued_at": NOW + issued, "expires_at": NOW + expires}
    )
    payload = grant.model_dump(mode="json", exclude={"signature"}, exclude_none=True)
    _assert_denied(grant.model_copy(update={"signature": _signature(payload)}), profile_scope)


def test_grant_window_and_protocol_domain_are_authenticated(profile_scope):
    grant = _signed(profile_scope, facts=FACTS, expires_at=NOW + 60)
    assert verify_learning(grant, **profile_scope) == FACTS
    for edit in ({"issued_at": NOW - 1}, {"expires_at": NOW + 61}, {"signature": "0" * 64}):
        _assert_denied(grant.model_copy(update=edit), profile_scope)
    _assert_denied(_signed(profile_scope, facts=FACTS, prefix=b"coach-profile-v1\n"), profile_scope)


@pytest.mark.parametrize("token", [None, "", "rotated-coach-test-token-" * 2])
def test_grant_does_not_authorize_without_current_site_key(profile_scope, monkeypatch, token):
    grant = _signed(profile_scope, facts=FACTS)
    if token is None:
        monkeypatch.delenv("AGENTHUB_COACH_LEARNING_KEY")
    else:
        monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", token)
    _assert_denied(grant, profile_scope)
