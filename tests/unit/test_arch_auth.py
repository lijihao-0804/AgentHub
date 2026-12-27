"""Exercise the production auth routes and repositories without opening a database."""

import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.dependencies import get_db_session
from apps.api.routes import auth
from packages.control_plane.auth import build_auth_service
from packages.control_plane.models import AuditLog, AuthSession, User
from packages.core.auth.security import PasswordService, decode_access_token, hash_refresh_token
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError


def test_core_auth_contract_does_not_load_control_plane():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
from packages.core.auth.service import AuthenticationResult, AuthService
from packages.core.auth.security import PasswordService
assert not any(name.startswith("packages.control_plane") for name in sys.modules)
""",
        ],
        check=True,
    )


def _row(value):
    result = Mock()
    result.scalar_one_or_none.return_value = value
    return result


@pytest.mark.asyncio
async def test_auth_routes_rotate_and_revoke_on_the_request_session():
    app = FastAPI()
    settings = Settings(testing=True)
    app.state.settings = settings
    app.include_router(auth.router)
    session = AsyncMock(spec=AsyncSession)
    app.dependency_overrides[get_db_session] = lambda: session
    added = []

    def add(row):
        row.id = uuid4()
        added.append(row)

    session.add.side_effect = add

    @app.middleware("http")
    async def identify(request, call_next):
        request.state.request_id = "auth-route"
        return await call_next(request)

    payload = {"email": "User@example.test", "password": "test-only-password"}
    cookie = settings.auth_refresh_cookie_name
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test/api/v1/auth/",
        headers={"Origin": "https://test"},
    ) as client:
        session.execute.return_value = _row(None)
        registered = await client.post("register", json=payload)
        assert registered.status_code == 201
        user, first, audit = added
        assert isinstance(user, User) and user.normalized_email == "user@example.test"
        assert isinstance(first, AuthSession) and first.user_id == user.id
        assert first.token_hash == hash_refresh_token(client.cookies[cookie])
        assert "httponly" in registered.headers["set-cookie"].lower()
        assert "refresh_token" not in registered.json()
        assert audit.actor_user_id == user.id

        user.is_active = True
        session.execute.return_value = _row(user)
        logged_in = await client.post("login", json=payload)
        assert logged_in.status_code == 200
        current = added[-2]
        assert current.family_id != first.family_id
        old = client.cookies[cookie]
        session.execute.return_value = _row(current)
        session.get.return_value = user
        refreshed = await client.post("refresh")
        assert refreshed.status_code == 200 and client.cookies[cookie] != old
        replacement = added[-2]
        assert current.replacement_session_id == replacement.id
        assert current.used_at == current.rotated_at and current.used_at is not None
        assert replacement.token_hash == hash_refresh_token(client.cookies[cookie])
        token = refreshed.json()["access_token"]
        assert decode_access_token(token, settings)["fid"] == str(current.family_id)
        assert replacement.family_id == current.family_id

        session.execute.return_value = _row(replacement)
        assert (await client.post("logout")).status_code == 200
        assert cookie not in client.cookies
        assert current.family_id in session.execute.call_args.args[0].compile().params.values()

        active = Mock()
        active.first.return_value = (first.id,)
        session.execute.return_value = active
        headers = {"Authorization": "Bearer " + registered.json()["access_token"]}
        assert (await client.post("logout-all", headers=headers)).status_code == 200
        assert user.id in session.execute.call_args.args[0].compile().params.values()

    audits = [row for row in added if isinstance(row, AuditLog)]
    assert [row.action for row in audits] == [
        "register",
        "login_success",
        "refresh",
        "logout",
        "logout_all",
    ]
    assert all(row.request_id == "auth-route" and row.actor_user_id == user.id for row in audits)
    assert session.commit.await_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("inactive", [False, True])
async def test_refresh_rejects_reuse_or_inactive_user_and_commits_family_revocation(inactive):
    session = AsyncMock(spec=AsyncSession)
    current = AuthSession(id=uuid4(), user_id=uuid4(), family_id=uuid4())
    if not inactive:
        current.used_at = datetime.now(UTC)
    session.execute.return_value = _row(current)
    session.get.return_value = User(id=current.user_id, is_active=not inactive)
    with pytest.raises(AgentHubError) as exc:
        await build_auth_service(Settings(testing=True)).refresh(
            session, refresh_token="synthetic-refresh", request_id="refresh-denied"
        )
    assert exc.value.status_code == 401
    assert exc.value.code == ("INVALID_REFRESH_TOKEN" if inactive else "REFRESH_TOKEN_REUSE")
    assert current.family_id in session.execute.call_args.args[0].compile().params.values()
    session.add.assert_called_once()
    audit = session.add.call_args.args[0]
    assert isinstance(audit, AuditLog)
    assert audit.action == ("refresh_invalid_user" if inactive else "refresh_reuse")
    assert audit.safe_metadata == {"outcome": "family_revoked"}
    session.commit.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_login_rejects_missing_and_inactive_users_uniformly():
    service = build_auth_service(Settings(testing=True))
    password = "test-only-password"
    user = User(id=uuid4(), is_active=False, password_hash=PasswordService().hash(password))
    for account in (None, user):
        session = AsyncMock(spec=AsyncSession)
        session.execute.return_value = _row(account)
        with pytest.raises(AgentHubError) as exc:
            await service.login(
                session, email="user@example.test", password=password, request_id="login-denied"
            )
        assert (exc.value.status_code, exc.value.code) == (401, "INVALID_CREDENTIALS")
        session.add.assert_called_once()
        audit = session.add.call_args.args[0]
        assert audit.action == "login_failure" and audit.actor_user_id is None
        assert audit.safe_metadata == {"reason": "invalid_credentials"}
        session.commit.assert_awaited_once_with()
