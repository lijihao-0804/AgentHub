from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.coach_auth import coach_access
from packages.control_plane.enums import OrganizationRole, WorkspaceRole
from packages.control_plane.models import OrganizationMembership, User, WorkspaceMembership
from packages.control_plane.repositories import SqlAlchemyTenantRepository, SqlAlchemyUserRepository
from packages.core.errors.exceptions import AgentHubError

pytestmark = pytest.mark.asyncio
TOKEN = "aB7_" * 8
ACTOR, WORKSPACE, AGENT, SUBJECT = (uuid4() for _ in range(4))
NIL = str(UUID(int=0))
AUTH = (b"authorization", f"Bearer {TOKEN}".encode())
SUB = (b"x-coach-subject", str(SUBJECT).encode())


@pytest.fixture
def request_factory(monkeypatch):
    for key, value in {
        "TOKEN": TOKEN,
        "ACTOR_ID": ACTOR,
        "WORKSPACE_ID": WORKSPACE,
        "AGENT_ID": AGENT,
    }.items():
        monkeypatch.setenv("AGENTHUB_COACH_" + key, str(value))

    def build(*headers):
        return Request(
            {
                "type": "http",
                "headers": list(headers),
                "state": {"request_id": "req", "trace_id": "trace"},
                "app": SimpleNamespace(state=SimpleNamespace(db_session_factory=MagicMock())),
            }
        )

    return build


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TOKEN", None),
        ("TOKEN", "x" * 31),
        ("TOKEN", TOKEN + " "),
        ("TOKEN", TOKEN + ",more"),
        ("TOKEN", TOKEN + "é"),
        ("ACTOR_ID", NIL),
        ("WORKSPACE_ID", "broken"),
        ("AGENT_ID", None),
    ],
)
async def test_invalid_configuration_fails_closed(request_factory, monkeypatch, key, value):
    key = "AGENTHUB_COACH_" + key
    if value is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, value)
    request = request_factory(AUTH, SUB)
    with pytest.raises(AgentHubError) as error:
        await coach_access(request)
    assert error.value.status_code == 503
    assert TOKEN not in str(error.value)
    request.app.state.db_session_factory.assert_not_called()


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [AUTH, (b"Authorization", AUTH[1])],
        [AUTH, (b"Origin", b"https://browser.invalid")],
        [AUTH, (b"cookie", b"session=private")],
        [AUTH, (b"Cookie", b"")],
        [(b"authorization", b"Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature")],
        [(b"authorization", b"Basic " + TOKEN.encode())],
        [(b"authorization", b"Bearer  " + TOKEN.encode())],
        [(b"authorization", AUTH[1] + b", " + AUTH[1])],
        [(b"authorization", AUTH[1] + b"\xff")],
        [(b"authorization", AUTH[1].lower())],
    ],
)
async def test_only_one_internal_bearer(request_factory, headers):
    request = request_factory(SUB, *headers)
    with pytest.raises(AgentHubError) as error:
        await coach_access(request)
    assert error.value.status_code == 401
    assert TOKEN not in str(error.value)
    request.app.state.db_session_factory.assert_not_called()


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [SUB, (b"X-Coach-Subject", SUB[1])],
        [(SUB[0], SUB[1] + b"," + SUB[1])],
        [(SUB[0], NIL.encode())],
        [(SUB[0], SUBJECT.hex.encode())],
        [(SUB[0], b"{" + SUB[1] + b"}")],
        [(SUB[0], b" " + SUB[1])],
    ],
)
async def test_only_one_non_nil_subject(request_factory, headers):
    request = request_factory(AUTH, *headers)
    with pytest.raises(AgentHubError) as error:
        await coach_access(request)
    assert error.value.status_code == 400
    request.app.state.db_session_factory.assert_not_called()


async def test_service_identity_and_live_permissions(request_factory, monkeypatch):
    request = request_factory(
        AUTH,
        SUB,
        (b"x-coach-actor-id", SUB[1]),
        (b"x-workspace-id", SUB[1]),
        (b"x-coach-agent-id", SUB[1]),
    )
    session = MagicMock(spec=AsyncSession)
    session.sync_session = SimpleNamespace(bind=None)
    factory = request.app.state.db_session_factory
    factory.return_value.__aenter__.return_value = session
    user = AsyncMock(return_value=SimpleNamespace(is_active=True))
    workspace = AsyncMock(return_value=SimpleNamespace(id=WORKSPACE, organization_id=uuid4()))
    org = AsyncMock(return_value=SimpleNamespace(role=OrganizationRole.MEMBER))
    member = AsyncMock(return_value=SimpleNamespace(role=WorkspaceRole.DEVELOPER))
    monkeypatch.setattr(SqlAlchemyUserRepository, "get_by_id", user)
    monkeypatch.setattr(SqlAlchemyTenantRepository, "get_workspace", workspace)
    monkeypatch.setattr(SqlAlchemyTenantRepository, "get_organization_membership", org)
    monkeypatch.setattr(SqlAlchemyTenantRepository, "get_workspace_membership", member)

    async def scalar(stmt):
        model = stmt.column_descriptions[0]["entity"]
        params = set(stmt.compile().params.values())
        assert ACTOR in params
        if model is User:
            return user.return_value.is_active
        if model is OrganizationMembership:
            assert workspace.return_value.organization_id in params
            return org.return_value.role
        assert model is WorkspaceMembership and WORKSPACE in params
        row = await member(WORKSPACE, ACTOR)
        return row.role if row is not None else None

    session.scalar.side_effect = scalar

    access = await coach_access(request)
    assert access.subject_id == SUBJECT
    assert access.agent_id == AGENT
    assert access.context.user_id == str(ACTOR)
    assert access.context.workspace_id == str(WORKSPACE)
    assert access.context.organization.principal.trace_id == "trace"
    assert "agent_run" in access.context.permissions
    user.assert_awaited_once_with(ACTOR)
    workspace.assert_awaited_once_with(WORKSPACE)
    member.assert_awaited_once_with(WORKSPACE, ACTOR)
    factory.return_value.__aexit__.assert_awaited_once()
    with pytest.raises(FrozenInstanceError):
        access.subject_id = ACTOR

    member.return_value.role = WorkspaceRole.VIEWER
    with pytest.raises(AgentHubError) as denied:
        await coach_access(request)
    assert denied.value.status_code == 403
    member.return_value = None
    with pytest.raises(AgentHubError) as revoked:
        await coach_access(request)
    assert revoked.value.status_code == 404
    for actor in (None, SimpleNamespace(is_active=False)):
        user.return_value = actor
        with pytest.raises(AgentHubError) as inactive:
            await coach_access(request)
        assert inactive.value.status_code == 403
    assert member.await_count == 3
