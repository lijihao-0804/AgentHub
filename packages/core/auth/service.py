"""Authentication contracts. The application supplies the persistence-bound service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

INVALID_CREDENTIALS = "Invalid email or password."


@dataclass(frozen=True)
class AuthenticationResult:
    user_id: UUID
    access_token: str
    refresh_token: str
    expires_in: int


class AuthService(Protocol):
    async def register(
        self,
        session: AsyncSession,
        *,
        email: str,
        password: str,
        request_id: str,
    ) -> AuthenticationResult: ...

    async def login(
        self,
        session: AsyncSession,
        *,
        email: str,
        password: str,
        request_id: str,
    ) -> AuthenticationResult: ...

    async def refresh(
        self,
        session: AsyncSession,
        *,
        refresh_token: str,
        request_id: str,
    ) -> AuthenticationResult: ...

    async def logout(
        self,
        session: AsyncSession,
        *,
        refresh_token: str | None,
        request_id: str,
        access_token: str | None = None,
    ) -> None: ...

    async def logout_all(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        request_id: str,
    ) -> None: ...
