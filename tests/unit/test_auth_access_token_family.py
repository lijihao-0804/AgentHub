"""Every access token has a revocable refresh-session family."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest

from packages.core.auth.security import InvalidAccessToken, decode_access_token, issue_access_token
from packages.core.config.settings import Settings


def test_access_token_binds_session_family() -> None:
    settings = Settings(testing=True)
    user_id, family_id = uuid4(), uuid4()
    now = datetime.now(UTC).replace(microsecond=0)

    token = issue_access_token(user_id, settings, now, family_id=family_id)
    claims = decode_access_token(token, settings)

    assert claims["fid"] == str(family_id)
    assert set(claims) == {"sub", "jti", "iat", "exp", "fid", "iss", "aud"}


def test_access_token_rejects_non_uuid_family() -> None:
    settings = Settings(testing=True)
    now = datetime.now(UTC).replace(microsecond=0)
    token = jwt.encode(
        {
            "sub": str(uuid4()),
            "jti": str(uuid4()),
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
            "fid": "not-a-uuid",
            "iss": "agenthub-auth",
            "aud": "agenthub-api",
        },
        settings.auth_jwt_secret,
        algorithm="HS256",
    )
    with pytest.raises(InvalidAccessToken):
        decode_access_token(token, settings)


def test_token_without_family_is_rejected() -> None:
    settings = Settings(testing=True)
    now = datetime.now(UTC).replace(microsecond=0)
    token = issue_access_token(uuid4(), settings, now, family_id=uuid4())
    claims = decode_access_token(token, settings)
    del claims["fid"]
    unsigned_family = jwt.encode(claims, settings.auth_jwt_secret, algorithm="HS256")
    with pytest.raises(InvalidAccessToken):
        decode_access_token(unsigned_family, settings)
