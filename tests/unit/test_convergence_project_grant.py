"""Synthetic site signatures, Coach routing and in-memory reservation checks."""

from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api.coach_auth import CoachAccess
from apps.api.coach_input import CoachTurn
from apps.api.routes import coach
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import PROJECT_REQUEST
from packages.threads.coach_binding import CoachBindings
from packages.threads.coach_requests import CoachRequest, reserve_request
from tests.unit.test_coach_grant import KEY, NOW, _signed
from tests.unit.test_coach_v1_identity import identity
from tests.unit.test_coach_v1_identity import store as bindings
from tests.unit.test_coach_v1_material import BASE, route
from tests.unit.test_coach_v1_replay import store

__all__ = ["bindings", "identity", "route", "store"]

_PRIMARY = "【S4】本人：缓存回填 Alpha。"
_OTHER = "【S9】非本人：合成记录 Beta。"
_MATERIAL = _PRIMARY + "\n" + _OTHER


def _body(scope, material=_MATERIAL, **changes):
    grant = _signed(
        scope, facts={"project": {"material": material}}, expires_at=NOW + 60, **changes
    )
    return dict(input_text=PROJECT_REQUEST, learning_context=grant.model_dump(exclude_none=True))


@pytest.mark.parametrize(
    "patch",
    [
        {"page_context": {"selected_text": _MATERIAL}},
        {"page_context": {"chapter_excerpt": _MATERIAL}},
        {"page_context": {"public_notes": _MATERIAL}},
        {"study_mode": "code", "practice_snapshot": _MATERIAL},
        {"input_text": _PRIMARY.replace("S4", "S\u200b4")},
    ],
)
def test_unsigned_source_cannot_enter_via_another_channel(patch):
    with pytest.raises(ValidationError) as rejected:
        CoachTurn.model_validate(BASE | patch)
    assert "Alpha" not in str(rejected.value)


@pytest.mark.asyncio
async def test_fresh_signature_cannot_adopt_another_users_or_revoked_thread(
    bindings, identity, monkeypatch
):
    factory, _ = bindings
    context, keys = identity
    service = CoachBindings(factory)
    await service.reserve(context, **keys)
    monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", KEY)
    monkeypatch.setattr("apps.api.coach_grant.time.time", lambda: NOW)
    monkeypatch.setattr(coach, "get_db_session_factory", lambda _: factory)
    reserve, submit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coach, "reserve_request", reserve)
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    for subject in (uuid4(), keys["subject_id"]):
        if subject == keys["subject_id"]:
            await service.revoke(context, **keys)
        access = CoachAccess(context, subject, keys["agent_id"])
        scope = dict(keys, subject_id=subject, client_token=BASE["client_token"])
        payload = CoachTurn.model_validate(BASE | _body(scope))
        with pytest.raises(AgentHubError) as denied:
            await coach.stream_turn(keys["conversation_id"], payload, Mock(), access)
        assert denied.value.status_code == 404
    reserve.assert_not_awaited()
    submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["subject_id", "conversation_id", "client_token"])
async def test_other_signed_scope_denied_before_reservation(route, field):
    replacement = uuid4().hex if field == "client_token" else uuid4()
    with pytest.raises(AgentHubError) as denied:
        await route.send(**_body(route.scope | {field: replacement}))
    assert denied.value.status_code == 403
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["repository_id", "commit_sha", "source_ref", "agent_version_id"])
async def test_site_locators_and_version_overrides_are_not_wire_fields(route, field):
    body = _body(route.scope)
    with pytest.raises(ValidationError):
        await route.send(**body, **{field: "synthetic"})
    body["learning_context"]["facts"]["project"][field] = "synthetic"
    with pytest.raises(ValidationError):
        await route.send(**body)
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_renewal_keeps_one_digest_and_even_unselected_source_drift_conflicts(route, store):
    async def reserve(_factory, _context, *, thread_id, client_token, digest):
        await reserve_request(
            store.factory,
            store.context,
            thread_id=store.keys["thread_id"],
            client_token=client_token,
            digest=digest,
        )

    route.reserve.side_effect = reserve
    await route.send(**_body(route.scope, issued_at=NOW - 1))
    await route.send(**_body(route.scope))
    assert (
        route.reserve.await_args_list[0].kwargs["digest"]
        == route.reserve.await_args.kwargs["digest"]
    )
    assert "Beta" not in str(route.submit.await_args.kwargs)
    with store.engine.connect() as db:
        assert db.scalars(
            select(CoachRequest.digest).where(
                CoachRequest.client_token == route.scope["client_token"]
            )
        ).all() == [route.reserve.await_args.kwargs["digest"]]
    route.submit.reset_mock()
    for changed in (
        _MATERIAL.replace("Beta", "Gamma"),
        _MATERIAL.replace("非本人", "团队"),
        _MATERIAL.replace("S9", "S8"),
        _OTHER + "\n" + _PRIMARY,
        _MATERIAL + " ",
    ):
        tampered = _body(route.scope)
        tampered["learning_context"]["facts"]["project"]["material"] = changed
        with pytest.raises(AgentHubError) as denied:
            await route.send(**tampered)
        assert denied.value.status_code == 403
        with pytest.raises(AgentHubError) as conflict:
            await route.send(**_body(route.scope, changed))
        assert conflict.value.code == "THREAD_TURN_IDEMPOTENCY_CONFLICT"
        assert conflict.value.status_code == 409
    route.submit.assert_not_awaited()
