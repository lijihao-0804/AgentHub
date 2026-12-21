"""Revocation: logout-all / single logout invalidate access tokens before expiry."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest

from apps.api.app import create_app
from packages.control_plane.auth import build_auth_service
from packages.control_plane.repositories import SqlAlchemyAuthSessionRepository
from packages.core.auth.security import decode_access_token
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import db_factory as _db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as _migrated
from tests.support.settings import declared_settings

db_factory = _db_factory
migrated_database = _migrated

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _family_active(factory, user_id: str, family_id: str) -> bool:
    async with factory() as session:
        return await SqlAlchemyAuthSessionRepository(session).is_family_active(
            UUID(user_id), UUID(family_id), datetime.now(UTC)
        )


async def test_logout_all_revokes_access_token_immediately(db_factory) -> None:
    settings = declared_settings(testing=True, database_url=TEST_DATABASE_URL)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    async with db_factory() as session:
        result = await build_auth_service(settings).register(
            session,
            email=f"rev-{uuid4().hex}@example.test",
            password="password-123",
            request_id="t-logout-all",
        )
    claims = decode_access_token(result.access_token, settings)
    assert await _family_active(db_factory, claims["sub"], claims["fid"])  # type: ignore[arg-type]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {result.access_token}"}
        first = await client.post("/api/v1/auth/logout-all", headers=headers)
        assert first.status_code == 200, first.text
        # The very same access token is now rejected before its natural expiry.
        second = await client.post("/api/v1/auth/logout-all", headers=headers)
        assert second.status_code == 401, second.text
        assert second.json()["error"]["code"] == "ACCESS_TOKEN_REVOKED"

    assert not await _family_active(
        db_factory, claims["sub"], claims["fid"]  # type: ignore[arg-type]
    )


async def test_single_logout_revokes_that_family_access_token(db_factory) -> None:
    settings = declared_settings(testing=True, database_url=TEST_DATABASE_URL)
    async with db_factory() as session:
        result = await build_auth_service(settings).register(
            session,
            email=f"one-{uuid4().hex}@example.test",
            password="password-123",
            request_id="t-logout",
        )
    claims = decode_access_token(result.access_token, settings)
    async with db_factory() as session:
        await build_auth_service(settings).logout(
            session, refresh_token=result.refresh_token, request_id="t-logout"
        )
    assert not await _family_active(
        db_factory, claims["sub"], claims["fid"]  # type: ignore[arg-type]
    )
