from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.audit import append_audit
from packages.control_plane.models import AuthSession, User
from packages.control_plane.repositories import (
    SqlAlchemyAuthSessionRepository,
    SqlAlchemyUserRepository,
)
from packages.control_plane.repository_contracts import AuthSessionRepository, UserRepository
from packages.core.auth.limits import MinuteBudget, password_work
from packages.core.auth.security import (
    ExpiredAccessToken,
    InvalidAccessToken,
    PasswordService,
    decode_access_token,
    hash_refresh_token,
    issue_access_token,
    new_refresh_token,
    normalize_email,
)
from packages.core.auth.service import INVALID_CREDENTIALS, AuthenticationResult, AuthService
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError

_LOGIN_FAILURES = MinuteBudget()


class _AuditWriter(Protocol):
    def __call__(
        self,
        session: AsyncSession,
        *,
        action: str,
        resource_type: str,
        resource_id: str | None,
        request_id: str,
        actor_user_id: UUID | None,
        safe_metadata: dict[str, str],
    ) -> object: ...


def build_auth_service(settings: Settings) -> AuthService:
    """Bind all persistence operations to the session supplied by each request."""
    return ControlPlaneAuthService(
        settings,
        users=SqlAlchemyUserRepository,
        sessions=SqlAlchemyAuthSessionRepository,
        audit=append_audit,
    )


class ControlPlaneAuthService:
    def __init__(
        self,
        settings: Settings,
        *,
        users: Callable[[AsyncSession], UserRepository],
        sessions: Callable[[AsyncSession], AuthSessionRepository],
        audit: _AuditWriter,
    ) -> None:
        self._users = users
        self._sessions = sessions
        self._audit = audit
        self.settings = settings
        self.passwords = PasswordService()

    async def register(
        self,
        session: AsyncSession,
        *,
        email: str,
        password: str,
        request_id: str,
    ) -> AuthenticationResult:
        users = self._users(session)
        normalized_email = normalize_email(email)
        # Bound CPU/memory use before checking out a database connection and do
        # the same password work for an existing address.
        password_hash = await password_work(self.passwords.hash, password)
        if await users.get_by_normalized_email(normalized_email) is not None:
            raise AgentHubError("REGISTRATION_UNAVAILABLE", "Registration unavailable.", 409)

        user = users.add(
            User(
                email=email.strip(),
                normalized_email=normalized_email,
                password_hash=password_hash,
            )
        )
        try:
            await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "REGISTRATION_UNAVAILABLE", "Registration unavailable.", 409
            ) from exc
        try:
            result = await self._create_session(
                session, user, request_id=request_id, action="register"
            )
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise
        return result

    async def login(
        self,
        session: AsyncSession,
        *,
        email: str,
        password: str,
        request_id: str,
    ) -> AuthenticationResult:
        users = self._users(session)
        user = await users.get_by_normalized_email(normalize_email(email))
        valid_password = await password_work(
            self.passwords.verify, user.password_hash if user else None, password
        )
        if user is None or not user.is_active or not valid_password:
            if _LOGIN_FAILURES.allow(user.id if user else None, 4) and _LOGIN_FAILURES.allow(
                "all", 128
            ):
                self._audit(
                    session,
                    action="login_failure",
                    resource_type="user",
                    resource_id=str(user.id) if user else None,
                    request_id=request_id,
                    actor_user_id=None,
                    safe_metadata={"reason": "invalid_credentials"},
                )
                await session.commit()
            raise AgentHubError("INVALID_CREDENTIALS", INVALID_CREDENTIALS, 401)

        result = await self._create_session(
            session, user, request_id=request_id, action="login_success"
        )
        await session.commit()
        return result

    async def refresh(
        self,
        session: AsyncSession,
        *,
        refresh_token: str,
        request_id: str,
    ) -> AuthenticationResult:
        sessions = self._sessions(session)
        current = await sessions.get_for_refresh_update(hash_refresh_token(refresh_token))
        if current is None:
            raise AgentHubError("INVALID_REFRESH_TOKEN", "Refresh session is invalid.", 401)

        now = datetime.now(UTC)
        user = await self._users(session).get_by_id(current.user_id)
        if user is None or not user.is_active:
            await sessions.revoke_family(current.family_id, now)
            self._audit(
                session,
                action="refresh_invalid_user",
                resource_type="auth_session",
                resource_id=str(current.id),
                request_id=request_id,
                actor_user_id=current.user_id,
                safe_metadata={"outcome": "family_revoked"},
            )
            await session.commit()
            raise AgentHubError("INVALID_REFRESH_TOKEN", "Refresh session is invalid.", 401)
        if current.used_at is not None or current.rotated_at is not None:
            await sessions.revoke_family(current.family_id, now)
            self._audit(
                session,
                action="refresh_reuse",
                resource_type="auth_session",
                resource_id=str(current.id),
                request_id=request_id,
                actor_user_id=current.user_id,
                safe_metadata={"outcome": "family_revoked"},
            )
            await session.commit()
            raise AgentHubError("REFRESH_TOKEN_REUSE", "Refresh session reuse detected.", 401)
        if current.revoked_at is not None:
            raise AgentHubError("REFRESH_TOKEN_REVOKED", "Refresh session is revoked.", 401)
        if current.expires_at <= now:
            raise AgentHubError("REFRESH_TOKEN_EXPIRED", "Refresh session has expired.", 401)

        # A signing failure must leave the presented refresh token usable.
        access_token = issue_access_token(
            current.user_id, self.settings, now, family_id=current.family_id
        )
        current.used_at = now
        current.rotated_at = now
        raw_next = new_refresh_token()
        replacement = AuthSession(
            user_id=current.user_id,
            family_id=current.family_id,
            token_hash=hash_refresh_token(raw_next),
            expires_at=now + timedelta(seconds=self.settings.auth_refresh_token_ttl_seconds),
        )
        session.add(replacement)
        await session.flush()
        current.replacement_session_id = replacement.id
        self._audit(
            session,
            action="refresh",
            resource_type="auth_session",
            resource_id=str(replacement.id),
            request_id=request_id,
            actor_user_id=current.user_id,
            safe_metadata={"outcome": "rotated"},
        )
        result = AuthenticationResult(
            user_id=current.user_id,
            access_token=access_token,
            refresh_token=raw_next,
            expires_in=self.settings.auth_access_token_ttl_seconds,
        )
        await session.commit()
        return result

    async def logout(
        self,
        session: AsyncSession,
        *,
        refresh_token: str | None,
        request_id: str,
        access_token: str | None = None,
    ) -> None:
        sessions = self._sessions(session)
        now = datetime.now(UTC)
        if access_token is not None:
            try:
                claims = decode_access_token(access_token, self.settings)
            except ExpiredAccessToken as exc:
                raise AgentHubError(
                    "ACCESS_TOKEN_EXPIRED", "Access token has expired.", 401
                ) from exc
            except InvalidAccessToken as exc:
                raise AgentHubError(
                    "INVALID_ACCESS_TOKEN", "Access token is invalid.", 401
                ) from exc
            # Never revoke a different account or browser session on a mixed request.
            user_id, family_id = UUID(str(claims["sub"])), UUID(str(claims["fid"]))
            statement = select(AuthSession).where(
                AuthSession.user_id == user_id,
                AuthSession.family_id == family_id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > now,
            )
            if refresh_token:
                statement = statement.where(
                    AuthSession.token_hash == hash_refresh_token(refresh_token)
                )
            current = await session.scalar(
                statement.order_by(AuthSession.id).limit(1).with_for_update()
            )
            if current is None:
                raise AgentHubError("ACCESS_TOKEN_REVOKED", "Access token is not active.", 401)
        elif refresh_token:
            current = await sessions.get_for_refresh_update(hash_refresh_token(refresh_token))
            if current is None or current.revoked_at is not None:
                return
        else:
            return
        await sessions.revoke_family(current.family_id, now)
        self._audit(
            session,
            action="logout",
            resource_type="auth_session",
            resource_id=str(current.id),
            request_id=request_id,
            actor_user_id=current.user_id,
            safe_metadata={"outcome": "family_revoked"},
        )
        await session.commit()

    async def logout_all(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        request_id: str,
    ) -> None:
        """Revoke every refresh family for the user (logout everywhere).

        Outstanding access tokens bound to any of those families become invalid
        immediately via the per-request session-family check.
        """
        now = datetime.now(UTC)
        await self._sessions(session).revoke_user_families(user_id, now)
        self._audit(
            session,
            action="logout_all",
            resource_type="user",
            resource_id=str(user_id),
            request_id=request_id,
            actor_user_id=user_id,
            safe_metadata={"outcome": "all_families_revoked"},
        )
        await session.commit()

    async def _create_session(
        self,
        session: AsyncSession,
        user: User,
        *,
        request_id: str,
        action: str,
    ) -> AuthenticationResult:
        now = datetime.now(UTC)
        raw_refresh = new_refresh_token()
        auth_session = AuthSession(
            user_id=user.id,
            family_id=uuid4(),
            token_hash=hash_refresh_token(raw_refresh),
            expires_at=now + timedelta(seconds=self.settings.auth_refresh_token_ttl_seconds),
        )
        session.add(auth_session)
        await session.flush()
        self._audit(
            session,
            action=action,
            resource_type="user",
            resource_id=str(user.id),
            request_id=request_id,
            actor_user_id=user.id,
            safe_metadata={"outcome": "success"},
        )
        return AuthenticationResult(
            user_id=user.id,
            access_token=issue_access_token(
                user.id, self.settings, now, family_id=auth_session.family_id
            ),
            refresh_token=raw_refresh,
            expires_in=self.settings.auth_access_token_ttl_seconds,
        )
