"""Voice uses Coach's real service authentication, binding checks and local subscriptions."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import Request, WebSocket
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import voice_access as voice
from apps.api.coach_boundary import CoachBoundary
from apps.api.coach_revocation import revoke_subscribers
from apps.api.coach_version import require_coach_version
from packages.control_plane.enums import OrganizationRole, WorkspaceRole
from packages.control_plane.models import OrganizationMembership, User, WorkspaceMembership
from packages.control_plane.repositories import SqlAlchemyTenantRepository, SqlAlchemyUserRepository
from packages.core.errors.exceptions import AgentHubError

pytestmark = pytest.mark.asyncio
TOKEN = "voice-test-only-" * 3
ACTOR, AGENT, SUBJECT, WORKSPACE, CONV, THREAD, VERSION = (uuid4() for _ in range(7))
PATH = f"/api/v1/coach/conversations/{CONV}/voice"
KEY = uuid4().hex


@pytest.fixture
def case(monkeypatch):
    monkeypatch.setenv("AGENTHUB_VOICE_ENABLED", "1")
    for name, value in dict(
        TOKEN=TOKEN, ACTOR_ID=ACTOR, WORKSPACE_ID=WORKSPACE, AGENT_ID=AGENT
    ).items():
        monkeypatch.setenv("AGENTHUB_COACH_" + name, str(value))
    factory = MagicMock()
    session = MagicMock(spec=AsyncSession)
    factory.return_value.__aenter__.return_value = session
    binding = SimpleNamespace(
        actor_id=ACTOR,
        subject_id=SUBJECT,
        conversation_id=CONV,
        workspace_id=WORKSPACE,
        agent_id=AGENT,
        thread_id=THREAD,
        revoked_at=None,
    )
    session.get.return_value = binding
    actor = SimpleNamespace(is_active=True)
    member = SimpleNamespace(role=WorkspaceRole.DEVELOPER)

    def scalar(stmt):
        model = stmt.column_descriptions[0]["entity"]
        if model is User:
            return actor.is_active
        if model is OrganizationMembership:
            return OrganizationRole.MEMBER
        if model is WorkspaceMembership:
            return member.role
        return session.scalar.return_value

    session.scalar.side_effect = scalar
    monkeypatch.setattr(SqlAlchemyUserRepository, "get_by_id", AsyncMock(return_value=actor))
    for method, result in {
        "get_workspace": SimpleNamespace(id=WORKSPACE, organization_id=uuid4()),
        "get_organization_membership": SimpleNamespace(role=OrganizationRole.MEMBER),
        "get_workspace_membership": member,
    }.items():
        monkeypatch.setattr(SqlAlchemyTenantRepository, method, AsyncMock(return_value=result))
    thread = SimpleNamespace(id=THREAD, created_by=ACTOR, workspace_id=WORKSPACE, agent_id=AGENT)
    resolver = AsyncMock(return_value=(thread, VERSION))
    monkeypatch.setattr(
        voice, "coach_threads", lambda factory: SimpleNamespace(resolve_agent_version=resolver)
    )
    check = AsyncMock(return_value=SimpleNamespace(runtime={}))
    monkeypatch.setattr(voice, "require_coach_version", check)
    app = SimpleNamespace(state=SimpleNamespace(db_session_factory=factory))
    ws = WebSocket(
        dict(
            type="websocket",
            path=PATH,
            raw_path=PATH.encode(),
            query_string=b"",
            app=app,
            headers=[
                (b"authorization", f"Bearer {TOKEN}".encode()),
                (b"x-coach-subject", str(SUBJECT).encode()),
                (b"x-voice-request", KEY.encode()),
                (b"x-request-id", b"untrusted"),
            ],
        ),
        AsyncMock(),
        AsyncMock(),
    )
    return SimpleNamespace(
        ws=ws,
        actor=actor,
        member=member,
        binding=binding,
        thread=thread,
        resolver=resolver,
        check=check,
        session=session,
        factory=factory,
    )


async def test_exact_ws_only_and_opt_in(case, monkeypatch):
    app = AsyncMock()
    boundary = CoachBoundary(app)
    send = AsyncMock()
    await boundary(case.ws.scope, AsyncMock(), send)
    app.assert_awaited_once()
    send.assert_not_awaited()
    for override in [
        dict(type="http", method="GET"),
        dict(root_path="/mount"),
        dict(raw_path=PATH.replace("voice", "%76oice").encode()),
        dict(query_string=b"token=1"),
        dict(headers=[(b"Origin", b"")]),
        dict(headers=[(b"COOKIE", b"")]),
        *(
            dict(path=p, raw_path=p.encode())
            for p in (
                PATH + "/",
                PATH + "/extra",
                PATH[:-5] + "runs",
                PATH.replace(str(CONV), str(UUID(int=0))),
                PATH.replace(str(CONV), CONV.hex),
            )
        ),
    ]:
        await boundary({**case.ws.scope, **override}, AsyncMock(), send)
    for value in ("", "true", "0"):
        monkeypatch.setenv("AGENTHUB_VOICE_ENABLED", value)
        await boundary(case.ws.scope, AsyncMock(), send)
        with pytest.raises(AgentHubError):
            await voice.authorize_voice(case.ws, CONV)
    app.assert_awaited_once()
    case.factory.assert_not_called()


@pytest.mark.parametrize(
    "header",
    [
        (b"origin", b"null"),
        (b"cookie", b""),
        (b"X-Voice-Request", KEY.encode()),
        (b"authorization", b""),
        (b"X-Coach-Subject", str(SUBJECT).encode()),
    ],
)
async def test_invalid_or_duplicate_headers(case, header):
    case.ws.scope["headers"].append(header)
    with pytest.raises(AgentHubError):
        await voice.authorize_voice(case.ws, CONV)
    case.factory.assert_not_called()


@pytest.mark.parametrize(
    "value", [None, b"", b"A" * 32, b"a" * 31, b"1" * 33, b"f" * 31 + b"\n", b"\xff" * 32]
)
async def test_invalid_request(case, value):
    case.ws.scope["headers"].pop(2)
    if value is not None:
        case.ws.scope["headers"].append((b"x-voice-request", value))
    with pytest.raises(AgentHubError):
        await voice.authorize_voice(case.ws, CONV)
    case.factory.assert_not_called()


async def test_bound_grant_and_revalidation(case):
    ws = case.ws
    grant = await voice.authorize_voice(ws, CONV)
    assert UUID(ws.state.request_id).int and grant.access.context.request_id == ws.state.request_id
    assert grant.access.context.permissions == {"agent_run", voice.WORKSPACE_READ}
    assert grant.access.subject_id == SUBJECT and grant.access.agent_id == AGENT
    assert (grant.thread_id, grant.agent_version_id, grant.request_key) == (THREAD, VERSION, KEY)
    assert TOKEN not in repr(grant)
    case.check.assert_awaited_once_with(case.factory, grant.access, VERSION)
    await voice.recheck_voice(ws, grant)
    for key in ("thread_id", "agent_version_id", "conversation_id", "request_key"):
        with pytest.raises(AgentHubError):
            await voice.recheck_voice(
                ws, replace(grant, **{key: uuid4().hex if key == "request_key" else uuid4()})
            )
    case.resolver.return_value = (case.thread, uuid4())
    with pytest.raises(AgentHubError):
        await voice.recheck_voice(ws, grant)


@pytest.mark.parametrize(
    "obj,field,value",
    [
        ("actor", "is_active", False),
        ("member", "role", WorkspaceRole.VIEWER),
        ("binding", "subject_id", uuid4()),
        ("binding", "actor_id", uuid4()),
        ("binding", "workspace_id", uuid4()),
        ("binding", "agent_id", uuid4()),
        ("binding", "conversation_id", uuid4()),
        ("binding", "thread_id", uuid4()),
        ("thread", "created_by", uuid4()),
        ("thread", "agent_id", uuid4()),
        ("thread", "workspace_id", uuid4()),
    ],
)
async def test_identity_drift(case, obj, field, value):
    grant = await voice.authorize_voice(case.ws, CONV)
    setattr(getattr(case, obj), field, value)
    with pytest.raises(AgentHubError):
        await voice.recheck_voice(case.ws, grant)


async def test_missing_version_pin_and_db_failure_are_sanitized(case, monkeypatch):
    monkeypatch.setattr(voice, "require_coach_version", require_coach_version)
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(VERSION))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", "a" * 64)
    case.session.scalar.return_value = None
    for failure in (None, RuntimeError(TOKEN)):
        case.session.get.side_effect = failure
        with pytest.raises(AgentHubError) as exc:
            await voice.authorize_voice(case.ws, CONV)
        assert exc.value.status_code == 503 and TOKEN not in str(exc.value)


async def test_delete_during_version_check_and_before_subscription(case):
    grant = await voice.authorize_voice(case.ws, CONV)

    def revoke(*_):
        case.binding.revoked_at = datetime.now(UTC)
        return case.check.return_value

    case.check.side_effect = revoke
    with pytest.raises(AgentHubError):
        await voice.authorize_voice(case.ws, CONV)
    async with voice.watch_voice(case.ws, grant) as event:
        assert event.is_set()
    assert case.ws.app.state.coach_subscriptions == {}


async def test_subscribe_local_delete_and_cleanup(case):
    grant = await voice.authorize_voice(case.ws, CONV)
    request = Request({"type": "http", "app": case.ws.app})
    async with voice.watch_voice(case.ws, grant) as first:
        async with voice.watch_voice(case.ws, grant) as second:
            revoke_subscribers(request, uuid4())
            assert not first.is_set() and not second.is_set()
            revoke_subscribers(request, THREAD)
            assert first.is_set() and second.is_set()
        assert case.ws.app.state.coach_subscriptions == {THREAD: {first}}
    assert case.ws.app.state.coach_subscriptions == {}


@pytest.mark.parametrize("change", ["commit_elsewhere", "outage", "timeout", "disabled"])
async def test_idle_worker_rechecks_persistent_access(case, monkeypatch, change):
    monkeypatch.setattr(voice, "_POLL_SECONDS", 0.001)
    grant = await voice.authorize_voice(case.ws, CONV)
    async with voice.watch_voice(case.ws, grant) as event:
        assert not event.is_set()
        if change == "commit_elsewhere":
            case.binding.revoked_at = datetime.now(UTC)
        elif change == "outage":
            case.session.get.side_effect = RuntimeError(TOKEN)
        elif change == "timeout":
            monkeypatch.setattr(voice, "_CHECK_TIMEOUT", 0.01)

            async def blocked(*args, **kwargs):
                await asyncio.Event().wait()

            case.session.get.side_effect = blocked
        else:
            monkeypatch.setenv("AGENTHUB_VOICE_ENABLED", "0")
        await asyncio.wait_for(event.wait(), 1)
    assert case.ws.app.state.coach_subscriptions == {}


async def test_delivery_reads_only_one_binding(case):
    grant = await voice.authorize_voice(case.ws, CONV)
    case.factory.reset_mock()
    case.session.get.reset_mock()
    await voice.recheck_delivery(case.ws, grant)
    case.factory.assert_called_once_with()
    case.session.get.assert_awaited_once()
    case.resolver.assert_awaited_once()
    case.check.assert_awaited_once()


@pytest.mark.parametrize(
    "field",
    [
        "workspace_id",
        "actor_id",
        "subject_id",
        "agent_id",
        "conversation_id",
        "thread_id",
        "revoked_at",
    ],
)
async def test_delivery_denies_changed_or_revoked_binding(case, field):
    grant = await voice.authorize_voice(case.ws, CONV)
    setattr(case.binding, field, datetime.now(UTC) if field == "revoked_at" else uuid4())
    with pytest.raises(AgentHubError) as error:
        await voice.recheck_delivery(case.ws, grant)
    assert error.value.status_code in (403, 404)


async def test_delivery_denies_grant_from_another_socket(case):
    grant = await voice.authorize_voice(case.ws, CONV)
    other = WebSocket({**case.ws.scope, "state": {}}, AsyncMock(), AsyncMock())
    with pytest.raises(AgentHubError):
        await voice.recheck_delivery(other, grant)


@pytest.mark.parametrize("timeout", [True, False])
async def test_delivery_fails_closed(case, monkeypatch, timeout):
    grant = await voice.authorize_voice(case.ws, CONV)
    assert voice._CHECK_TIMEOUT == 3.0
    monkeypatch.setattr(voice, "_CHECK_TIMEOUT", 0.01)

    async def unavailable(*args, **kwargs):
        if timeout:
            await asyncio.Event().wait()
        raise RuntimeError(TOKEN)

    case.session.get.side_effect = unavailable
    with pytest.raises(AgentHubError) as error:
        await voice.recheck_delivery(case.ws, grant)
    assert error.value.status_code == 503 and TOKEN not in str(error.value)


async def test_interrupt_waits_for_already_started_authorization_read():
    started = asyncio.Event()
    release = asyncio.Event()
    released = asyncio.Event()

    async def bounded_check():
        started.set()
        await release.wait()
        released.set()

    task = asyncio.create_task(voice._finish_read(bounded_check()))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert released.is_set()
