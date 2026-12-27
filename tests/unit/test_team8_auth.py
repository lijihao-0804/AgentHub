"""Short local checks of the auth routes, identity claims and admission limits."""

import threading
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import jwt
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.dependencies import get_db_session
from apps.api.routes import auth
from packages.control_plane import auth as service
from packages.control_plane.models import AuthSession
from packages.core.auth import limits
from packages.core.auth.security import InvalidAccessToken, decode_access_token, issue_access_token
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers


@pytest.fixture
def app():
    application = FastAPI()
    application.state.settings = Settings(testing=True, _env_file=None)
    application.state.session = AsyncMock(spec=AsyncSession)
    application.include_router(auth.router)
    install_error_handlers(application)

    @application.middleware("http")
    async def identify(request, call_next):
        request.state.request_id = "team8"
        return await call_next(request)

    async def db():
        return application.state.session

    application.dependency_overrides[get_db_session] = db
    return application


@pytest.mark.parametrize("claim", ["iss", "aud", "fid"])
@pytest.mark.parametrize("missing", [True, False])
def test_team8_bound_identity_requires_audience_issuer_and_family(app, claim, missing):
    settings = app.state.settings
    token = issue_access_token(uuid4(), settings, family_id=uuid4())
    claims = decode_access_token(token, settings)
    assert claims["iss"] == "agenthub-auth" and claims["aud"] == "agenthub-api"
    if missing:
        del claims[claim]
    else:
        claims[claim] = "other-service"
    with pytest.raises(InvalidAccessToken):
        decode_access_token(
            jwt.encode(claims, settings.auth_jwt_secret, algorithm="HS256"), settings
        )


@pytest.mark.asyncio
async def test_team8_bearer_only_logout_revokes_the_bound_family(app):
    session = app.state.session
    current = AuthSession(id=uuid4(), user_id=uuid4(), family_id=uuid4())
    session.scalar.return_value = current
    token = issue_access_token(current.user_id, app.state.settings, family_id=current.family_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        headers = {"Authorization": f"Bearer {token}"}
        logged_out = await client.post("/api/v1/auth/logout", headers=headers)
        assert logged_out.status_code == 200
        lookup = session.scalar.await_args.args[0].compile().params.values()
        assert current.user_id in lookup and current.family_id in lookup
        assert current.family_id in session.execute.await_args.args[0].compile().params.values()
        session.commit.assert_awaited_once()
        session.scalar.return_value = None
        revoked = await client.post("/api/v1/auth/logout", headers=headers)
        assert revoked.status_code == 401
        session.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["refresh", "logout"])
@pytest.mark.parametrize(
    "origin", [None, "null", "https://other.test", "http://test", "https://test:8443"]
)
async def test_team8_cookie_requires_matching_origin(app, endpoint, origin):
    headers = {"Origin": origin} if origin else {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
        cookies={app.state.settings.auth_refresh_cookie_name: "local-only"},
    ) as client:
        response = await client.post(f"/api/v1/auth/{endpoint}", headers=headers)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "ORIGIN_DENIED"
        assert "set-cookie" not in response.headers
        app.state.session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["register", "login", "refresh", "logout", "logout-all"])
async def test_team8_auth_limit_applies_before_session_work(app, endpoint, monkeypatch):
    monkeypatch.setattr(limits, "monotonic", lambda: 123.0)
    budget = app.state.auth_budget = limits.MinuteBudget()
    for _ in range(auth._PER_MINUTE[endpoint]):
        assert budget.allow((endpoint, "127.0.0.1"), auth._PER_MINUTE[endpoint])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.post(f"/api/v1/auth/{endpoint}", json={})
    assert response.status_code == 429 and response.headers["Retry-After"] == "60"
    assert response.json()["error"]["code"] == "AUTH_RATE_LIMITED"
    app.state.session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_team8_documented_next_proxy_only_in_local_environment(app):
    headers = {"Origin": "http://127.0.0.1:3000", "Sec-Fetch-Site": "same-origin"}
    app.state.settings.environment = "local"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
    ) as client:
        response = await client.post("/api/v1/auth/logout", headers=headers)
        assert response.status_code == 200
        app.state.settings.environment = "production"
        response = await client.post("/api/v1/auth/logout", headers=headers)
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_team8_bounded_password_work_uses_dedicated_pool(monkeypatch):
    name = await limits.password_work(lambda: threading.current_thread().name)
    assert name.startswith("agenthub-password")
    monkeypatch.setattr(limits, "_CAPACITY", threading.BoundedSemaphore(0))
    with pytest.raises(AgentHubError) as exc:
        await limits.password_work(lambda: pytest.fail("work was admitted"))
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_team8_login_failure_audit_budget(app, monkeypatch):
    monkeypatch.setattr(service, "_LOGIN_FAILURES", limits.MinuteBudget())
    session = app.state.session
    session.execute.return_value = Mock(scalar_one_or_none=lambda: None)
    auth_service = service.build_auth_service(app.state.settings)
    monkeypatch.setattr(auth_service.passwords, "verify", lambda *_: False)
    for _ in range(8):
        with pytest.raises(AgentHubError) as exc:
            await auth_service.login(
                session, email="local@example.test", password="test-only", request_id="team8"
            )
        assert exc.value.code == "INVALID_CREDENTIALS"
    assert 0 < session.add.call_count == session.commit.await_count < 8
