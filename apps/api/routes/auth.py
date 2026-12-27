from __future__ import annotations

from hashlib import blake2s
from secrets import token_bytes
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth_dependencies import get_current_principal
from apps.api.dependencies import get_db_session
from apps.api.schemas.auth import AuthResponse, CredentialsRequest, LogoutResponse
from packages.control_plane.auth import build_auth_service
from packages.core.auth.limits import MinuteBudget, throttled
from packages.core.auth.security import normalize_email
from packages.core.auth.service import AuthenticationResult
from packages.core.config.settings import DEVELOPMENT_ENVIRONMENTS, Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext

_PER_MINUTE = {"register": 12, "login": 20, "refresh": 60, "logout": 30, "logout-all": 15}
_REGISTRATIONS_PER_ADDRESS = 4
_REGISTRATIONS_PER_APP = 120
_REGISTRATION_KEY = token_bytes(32)


def _admit_registration(request: Request, email: str) -> None:
    # Charge all attempts equally, before checking the user or hashing the
    # password. Keep this budget independent of login and session renewal.
    state = request.app.state
    if not hasattr(state, "registration_budget"):
        state.registration_budget = MinuteBudget()
    budget = state.registration_budget
    address = blake2s(normalize_email(email).encode(), key=_REGISTRATION_KEY).digest()
    if not budget.allow(address, _REGISTRATIONS_PER_ADDRESS) or not budget.allow(
        "all", _REGISTRATIONS_PER_APP
    ):
        raise throttled()


def _origin(value: str) -> tuple[str, str, int] | None:
    if (
        not value.isascii()
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)
        or any(ch in "/?#@\\," for ch in value.split("://", 1)[-1])
    ):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        port = parsed.port
    except ValueError:
        return None
    if port == 0 or parsed.netloc.endswith(":"):
        return None
    return parsed.scheme, parsed.hostname, port or (443 if parsed.scheme == "https" else 80)


async def _admit(request: Request) -> None:
    state = request.app.state
    if not hasattr(state, "auth_budget"):
        state.auth_budget = MinuteBudget()
    endpoint = request.url.path.rstrip("/").rsplit("/", 1)[-1]
    peer = request.client.host if request.client else "unknown"
    # Only the deployment's trusted ASGI proxy may establish client and scheme.
    if not state.auth_budget.allow((endpoint, peer), _PER_MINUTE[endpoint]):
        raise throttled()
    cookie = state.settings.auth_refresh_cookie_name in request.cookies
    origins = request.headers.getlist("origin")
    fetch_site = request.headers.getlist("sec-fetch-site")
    if not origins and not fetch_site and not (cookie and endpoint in {"refresh", "logout"}):
        return
    origin = _origin(origins[0]) if len(origins) == 1 else None
    target = _origin(f"{request.url.scheme}://{request.url.netloc}")
    allowed = {target}
    # The documented local Next rewrite changes Host to 127.0.0.1:8000.
    if (
        state.settings.environment.lower() in DEVELOPMENT_ENVIRONMENTS
        and target == ("http", "127.0.0.1", 8000)
        and fetch_site == ["same-origin"]
    ):
        allowed.add(("http", "127.0.0.1", 3000))
    allowed.update(_origin(item) for item in getattr(state.settings, "auth_allowed_origins", ()))
    if (
        origin is None
        or origin not in allowed
        or len(request.headers.getlist("host")) != 1
        or (fetch_site and fetch_site not in (["same-origin"], ["same-site"]))
    ):
        raise AgentHubError("ORIGIN_DENIED", "Request origin is not allowed.", 403)


router = APIRouter(prefix="/api/v1/auth", tags=["auth"], dependencies=[Depends(_admit)])
db_session_dependency = Depends(get_db_session)
principal_dependency = Depends(get_current_principal)


def set_refresh_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        key=settings.auth_refresh_cookie_name,
        value=token,
        max_age=settings.auth_refresh_token_ttl_seconds,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite=settings.auth_refresh_cookie_samesite,
        path=settings.auth_refresh_cookie_path,
    )


def delete_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.auth_refresh_cookie_name,
        httponly=True,
        secure=settings.refresh_cookie_secure,
        samesite=settings.auth_refresh_cookie_samesite,
        path=settings.auth_refresh_cookie_path,
    )


def to_response(result: AuthenticationResult) -> AuthResponse:
    return AuthResponse(
        user_id=str(result.user_id),
        access_token=result.access_token,
        expires_in=result.expires_in,
    )


@router.post("/register", response_model=AuthResponse, status_code=201)
async def register(
    payload: CredentialsRequest,
    request: Request,
    response: Response,
    session: AsyncSession = db_session_dependency,
) -> AuthResponse:
    _admit_registration(request, payload.email)
    settings: Settings = request.app.state.settings
    result = await build_auth_service(settings).register(
        session,
        email=payload.email,
        password=payload.password,
        request_id=request.state.request_id,
    )
    set_refresh_cookie(response, result.refresh_token, settings)
    return to_response(result)


@router.post("/login", response_model=AuthResponse)
async def login(
    payload: CredentialsRequest,
    request: Request,
    response: Response,
    session: AsyncSession = db_session_dependency,
) -> AuthResponse:
    settings: Settings = request.app.state.settings
    result = await build_auth_service(settings).login(
        session,
        email=payload.email,
        password=payload.password,
        request_id=request.state.request_id,
    )
    set_refresh_cookie(response, result.refresh_token, settings)
    return to_response(result)


@router.post("/refresh", response_model=AuthResponse)
async def refresh(
    request: Request,
    response: Response,
    session: AsyncSession = db_session_dependency,
) -> AuthResponse:
    settings: Settings = request.app.state.settings
    refresh_token = request.cookies.get(settings.auth_refresh_cookie_name)
    if not refresh_token:
        raise AgentHubError("INVALID_REFRESH_TOKEN", "Refresh session is invalid.", 401)
    result = await build_auth_service(settings).refresh(
        session,
        refresh_token=refresh_token,
        request_id=request.state.request_id,
    )
    set_refresh_cookie(response, result.refresh_token, settings)
    return to_response(result)


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    request: Request,
    response: Response,
    session: AsyncSession = db_session_dependency,
) -> LogoutResponse:
    settings: Settings = request.app.state.settings
    access_token = None
    authorization = request.headers.getlist("authorization")
    if authorization:
        scheme, _, access_token = authorization[0].partition(" ")
        if len(authorization) != 1 or scheme.lower() != "bearer" or not access_token:
            raise AgentHubError("INVALID_ACCESS_TOKEN", "Access token is invalid.", 401)
    await build_auth_service(settings).logout(
        session,
        refresh_token=request.cookies.get(settings.auth_refresh_cookie_name),
        access_token=access_token,
        request_id=request.state.request_id,
    )
    delete_refresh_cookie(response, settings)
    return LogoutResponse()


@router.post("/logout-all", response_model=LogoutResponse)
async def logout_all(
    request: Request,
    response: Response,
    principal: PrincipalContext = principal_dependency,
    session: AsyncSession = db_session_dependency,
) -> LogoutResponse:
    settings: Settings = request.app.state.settings
    await build_auth_service(settings).logout_all(
        session,
        user_id=UUID(principal.user_id),
        request_id=request.state.request_id,
    )
    delete_refresh_cookie(response, settings)
    return LogoutResponse()
