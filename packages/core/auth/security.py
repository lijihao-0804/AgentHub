from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from functools import cache
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from pydantic import SecretStr

from packages.core.config.settings import Settings

ACCESS_ISSUER = "agenthub-auth"
ACCESS_AUDIENCE = "agenthub-api"
_ACCESS_CLAIMS = ("sub", "jti", "iat", "exp", "iss", "aud", "fid")


def _jwt_key(settings: Settings) -> str:
    key = settings.auth_jwt_secret
    return key.get_secret_value() if isinstance(key, SecretStr) else key


class InvalidAccessToken(ValueError):
    """Raised when an access token is invalid or contains unsupported claims."""


class ExpiredAccessToken(InvalidAccessToken):
    """Raised when an access token has expired."""


@cache
def _dummy_hash() -> str:
    # Generate once on the verification worker, never on the request event loop.
    return PasswordHasher().hash(secrets.token_urlsafe(32))


class PasswordService:
    def __init__(self) -> None:
        self._hasher = PasswordHasher()

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, password_hash: str | None, password: str) -> bool:
        dummy = _dummy_hash()
        try:
            verified = self._hasher.verify(password_hash or dummy, password)
            return bool(password_hash) and verified
        except (InvalidHashError, VerificationError, VerifyMismatchError):
            return False


def normalize_email(email: str) -> str:
    return email.strip().casefold()


def new_refresh_token() -> str:
    return secrets.token_urlsafe(64)


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_access_token(
    user_id: UUID,
    settings: Settings,
    now: datetime | None = None,
    *,
    family_id: UUID,
) -> str:
    if not isinstance(family_id, UUID):
        raise ValueError("access tokens require a session family")
    issued_at = now or datetime.now(UTC)
    claims = {
        "iss": ACCESS_ISSUER,
        "aud": ACCESS_AUDIENCE,
        "fid": str(family_id),
        "sub": str(user_id),
        "jti": str(uuid4()),
        "iat": int(issued_at.timestamp()),
        "exp": int(
            (issued_at + timedelta(seconds=settings.auth_access_token_ttl_seconds)).timestamp()
        ),
    }
    return jwt.encode(claims, _jwt_key(settings), algorithm="HS256")


def decode_access_token(token: str, settings: Settings) -> dict[str, object]:
    try:
        claims = jwt.decode(
            token,
            _jwt_key(settings),
            algorithms=["HS256"],
            issuer=ACCESS_ISSUER,
            audience=ACCESS_AUDIENCE,
            options={"require": list(_ACCESS_CLAIMS), "strict_aud": True},
        )
    except jwt.ExpiredSignatureError as exc:
        raise ExpiredAccessToken("access token expired") from exc
    except (jwt.InvalidTokenError, TypeError, ValueError, OverflowError) as exc:
        raise InvalidAccessToken("invalid access token") from exc

    if set(claims) != set(_ACCESS_CLAIMS):
        raise InvalidAccessToken("unsupported access token claims")
    if type(claims["iat"]) is not int or type(claims["exp"]) is not int:
        raise InvalidAccessToken("invalid access token timestamps")
    for field in ("sub", "jti", "fid"):
        if not isinstance(claims[field], str):
            raise InvalidAccessToken("invalid access token identity claims")
        try:
            UUID(claims[field])
        except ValueError as exc:
            raise InvalidAccessToken("invalid access token identity claims") from exc
    return claims
