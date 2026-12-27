"""Real, revocable session families for synthetic PostgreSQL API principals."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.control_plane.models import AuthSession
from packages.core.auth.security import hash_refresh_token, issue_access_token, new_refresh_token
from packages.core.config.settings import Settings


async def session_token(
    factory: async_sessionmaker[AsyncSession], user_id: UUID, settings: Settings
) -> str:
    family = uuid4()
    async with factory() as session:
        session.add(
            AuthSession(
                family_id=family,
                user_id=user_id,
                token_hash=hash_refresh_token(new_refresh_token()),
                expires_at=datetime.now(UTC)
                + timedelta(seconds=settings.auth_refresh_token_ttl_seconds),
            )
        )
        await session.commit()
    return issue_access_token(user_id, settings, family_id=family)


class SessionAuth(httpx.Auth):
    """Supply one family per async client even for synchronous client factories."""

    def __init__(self, app, user_id: UUID, settings: Settings):
        self.app, self.user_id, self.settings = app, user_id, settings
        self._lock = asyncio.Lock()
        self._token = None

    async def async_auth_flow(self, request):
        async with self._lock:
            if self._token is None:
                self._token = await session_token(
                    self.app.state.db_session_factory, self.user_id, self.settings
                )
        if "Authorization" not in request.headers:
            request.headers["Authorization"] = "Bearer " + self._token
        yield request
