"""Registration admission before password work using only synthetic ASGI requests."""

from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.exc import IntegrityError

from apps.api.routes import auth
from packages.control_plane import auth as service
from packages.control_plane.models import User
from packages.core.auth import limits
from tests.unit.test_team8_auth import app as app

pytestmark = pytest.mark.asyncio


async def _register(app, email, peer="127.0.0.1"):
    transport = httpx.ASGITransport(app=app, client=(peer, 10001))
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
        return await client.post(
            "/api/v1/auth/register", json={"email": email, "password": "synthetic-password"}
        )


@pytest.fixture
def attempts(app, monkeypatch):
    clock = [121.0]
    monkeypatch.setattr(limits, "monotonic", lambda: clock[0])
    work = AsyncMock(return_value="synthetic-hash")
    monkeypatch.setattr(service, "password_work", work)
    session = app.state.session
    session.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=None))

    def assign(row):
        row.id = uuid4()

    session.add.side_effect = assign
    return clock, work, session


async def test_address_budget_counts_success_and_duplicate_before_expensive_work(app, attempts):
    clock, work, session = attempts
    created = await _register(app, "Example@example.test")
    assert created.status_code == 201 and created.json()["access_token"]
    assert app.state.settings.auth_refresh_cookie_name in created.cookies
    session.execute.return_value.scalar_one_or_none.return_value = User(id=uuid4())
    for _ in range(auth._REGISTRATIONS_PER_ADDRESS - 1):
        duplicate = await _register(app, "  EXAMPLE@example.TEST ")
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "REGISTRATION_UNAVAILABLE"
        assert "example.test" not in duplicate.text.lower()
        assert "set-cookie" not in duplicate.headers
    limited = await _register(app, "example@example.test", peer="127.0.0.2")
    assert limited.status_code == 429 and limited.headers["Retry-After"] == "60"
    assert "set-cookie" not in limited.headers
    assert work.await_count == session.execute.await_count == auth._REGISTRATIONS_PER_ADDRESS
    assert "example" not in repr(app.state.registration_budget._counts)
    assert (await _register(app, "second@example.test")).status_code == 409
    clock[0] += 60
    assert (await _register(app, "example@example.test")).status_code == 409
    session.commit.assert_awaited_once()


async def test_duplicate_lookup_and_insert_conflict_have_the_same_public_error(app, attempts):
    _, work, session = attempts
    session.execute.return_value.scalar_one_or_none.return_value = User(id=uuid4(), is_active=False)
    existing = await _register(app, "existing@example.test")
    session.execute.return_value.scalar_one_or_none.return_value = None
    session.flush.side_effect = IntegrityError("synthetic", {}, ValueError("duplicate"))
    conflict = await _register(app, "conflict@example.test")
    assert existing.status_code == conflict.status_code == 409
    assert existing.json() == conflict.json()
    assert "set-cookie" not in existing.headers and "set-cookie" not in conflict.headers
    assert work.await_count == 2
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_app_budget_is_shared_by_addresses_and_is_separate_from_login(
    app, attempts, monkeypatch
):
    clock, work, session = attempts
    monkeypatch.setattr(auth, "_REGISTRATIONS_PER_APP", 2)
    assert (await _register(app, "one@example.test")).status_code == 201
    assert (await _register(app, "two@example.test", peer="127.0.0.2")).status_code == 201
    limited = await _register(app, "three@example.test")
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "AUTH_RATE_LIMITED"
    assert work.await_count == session.execute.await_count == 2
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.post(
            "/api/v1/auth/login",
            json={"email": "other@example.test", "password": "synthetic-password"},
        )
    assert response.status_code == 401
    clock[0] += 60
    assert (await _register(app, "three@example.test")).status_code == 201
