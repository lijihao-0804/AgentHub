"""Two independent app registries, one synthetic database, no provider or network."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

from apps.api import voice_access
from apps.api.coach_revocation import revoke_subscribers
from apps.api.routes import voice, voice_evaluation
from packages.control_plane.rbac import EVALUATION_READ
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from tests.unit import test_voice_access as access
from tests.unit import test_voice_transport as transport

case = access.case
lab = transport.lab


@pytest_asyncio.fixture
async def workers(case):
    grant = await voice_access.authorize_voice(case.ws, access.CONV)
    org = grant.access.context.organization.organization_id.replace("-", "")
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for table, columns, values in [
            ("users", "id,is_active", (access.ACTOR.hex, 1)),
            ("workspaces", "id,organization_id", (access.WORKSPACE.hex, org)),
            (
                "organization_memberships",
                "user_id,organization_id,role",
                (access.ACTOR.hex, org, "MEMBER"),
            ),
            (
                "workspace_memberships",
                "user_id,workspace_id,organization_id,role",
                (access.ACTOR.hex, access.WORKSPACE.hex, org, "DEVELOPER"),
            ),
            (
                "agent_threads",
                "id,workspace_id,created_by,agent_id",
                (access.THREAD.hex, access.WORKSPACE.hex, access.ACTOR.hex, access.AGENT.hex),
            ),
            (
                "coach_bindings",
                "workspace_id,conversation_id,thread_id,subject_id,actor_id,"
                "agent_id,created_at,revoked_at",
                (
                    access.WORKSPACE.hex,
                    access.CONV.hex,
                    access.THREAD.hex,
                    access.SUBJECT.hex,
                    access.ACTOR.hex,
                    access.AGENT.hex,
                    "2026-01-01 00:00:00",
                    None,
                ),
            ),
        ]:
            conn.exec_driver_sql(f"CREATE TABLE {table} ({columns})")
            conn.exec_driver_sql(
                f"INSERT INTO {table} VALUES ({','.join('?' for _ in values)})", values
            )

    reads = []

    @event.listens_for(engine, "before_cursor_execute")
    def observe(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT"):
            reads.append(statement)

    @asynccontextmanager
    async def factory():
        with Session(engine) as session:
            yield SimpleNamespace(get=AsyncMock(wraps=session.get))

    case.ws.app.state.db_session_factory = factory
    other = Request({"type": "http", "app": FastAPI()})
    stop = asyncio.Event()
    case.ws.app.state.coach_subscriptions = {access.THREAD: {stop}}

    def change(sql="UPDATE coach_bindings SET revoked_at=CURRENT_TIMESTAMP"):
        with engine.begin() as conn:
            conn.exec_driver_sql(sql)
        revoke_subscribers(other, access.THREAD)
        assert not stop.is_set()

    media = voice.Media(case.ws, grant, stop)
    media.committed = media.started
    media.output_size = 2
    case.ws.send_bytes = AsyncMock()
    case.ws.send_json = AsyncMock()
    try:
        yield media, change, reads
    finally:
        await media.aclose()
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE users SET is_active=0",
        "DELETE FROM organization_memberships",
        "UPDATE workspace_memberships SET role='VIEWER'",
        "DELETE FROM workspace_memberships",
        "UPDATE coach_bindings SET revoked_at=CURRENT_TIMESTAMP",
        "UPDATE agent_threads SET created_by='another'",
    ],
)
async def test_one_read_per_packet_and_no_delivery_after_remote_change(workers, sql):
    media, change, reads = workers
    await media.emit(b"ok")
    assert len(reads) == 1
    change(sql)
    with pytest.raises(AgentHubError):
        await media.emit(b"private")
    assert media.denied.is_set() and len(reads) == 2
    media.ws.send_bytes.assert_awaited_once_with(b"ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [b"private", None])
async def test_remote_change_blocks_buffered_pcm_and_commit(workers, queued):
    media, change, reads = workers
    media.queue.put_nowait(b"ok")
    media.queue.put_nowait(queued)
    source = media._authorized_frames()
    assert await anext(source) == b"ok"
    change()
    with pytest.raises(AgentHubError):
        await anext(source)
    assert media.denied.is_set() and len(reads) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("final", [False, True])
async def test_stalled_send_cancelled_without_local_event(workers, final, monkeypatch):
    media, change, _ = workers
    monkeypatch.setattr(voice, "_BLOCKED_SEND_POLL", 0.01)
    monkeypatch.setattr(voice, "recheck_voice", voice_access.recheck_delivery)
    cancelled = asyncio.Event()

    async def blocked(item):
        change()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    sender = media.ws.send_json if final else media.ws.send_bytes
    sender.side_effect = blocked
    async with asyncio.timeout(1):
        with pytest.raises(AgentHubError):
            await (media.deliver_done("private") if final else media.emit(b"private"))
    assert cancelled.is_set() and media.denied.is_set()
    sender.assert_awaited_once()


def test_disconnect_cannot_replay_reserved_key_on_another_socket(lab):
    lab.ledger.reserve.side_effect = [
        uuid4(),
        AgentHubError("VOICE_DUPLICATE", "Already reserved.", 409),
    ]
    with lab.open() as ws:
        assert ws.receive_json()["type"] == "ready"
    calls = list(lab.provider.calls)
    with pytest.raises(WebSocketDisconnect), lab.open():
        pytest.fail("duplicate accepted")
    assert lab.provider.calls == calls
    assert [call.kwargs["request_key"] for call in lab.ledger.reserve.await_args_list] == [
        lab.grant.request_key
    ] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "missing", "actor", "org", "role", "logout"])
async def test_summary_rechecks_after_aggregation_before_first_byte(case, change, monkeypatch):
    grant = await voice_access.authorize_voice(case.ws, access.CONV)
    ctx = grant.access.context.model_copy(update={"permissions": frozenset({EVALUATION_READ})})
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(voice_evaluation.router)
    dependency = voice_evaluation.knowledge_dependencies
    current = ctx
    if change == "missing":
        current = ctx.model_copy(
            update={
                "organization": ctx.organization.model_copy(
                    update={
                        "principal": ctx.organization.principal.model_copy(update={"user_id": None})
                    }
                )
            }
        )
    app.dependency_overrides[dependency.get_agent_run_workspace_context] = lambda: current
    refresh = AsyncMock(side_effect=lambda *_: current)
    monkeypatch.setattr(dependency, "get_agent_run_workspace_context", refresh)

    @asynccontextmanager
    async def factory():
        yield SimpleNamespace(scalars=AsyncMock(return_value=[]))

    app.state.db_session_factory = factory

    def aggregate(_):
        nonlocal current
        if change == "actor":
            principal = ctx.organization.principal.model_copy(update={"user_id": str(uuid4())})
            current = ctx.model_copy(
                update={
                    "organization": ctx.organization.model_copy(update={"principal": principal})
                }
            )
        elif change == "org":
            current = ctx.model_copy(
                update={
                    "organization": ctx.organization.model_copy(
                        update={"organization_id": str(uuid4())}
                    )
                }
            )
        elif change == "role":
            current = ctx.model_copy(update={"permissions": frozenset()})
        elif change == "logout":
            refresh.side_effect = AgentHubError("AUTHENTICATION_REQUIRED", "Expired.", 401)
        return []

    monkeypatch.setattr(voice_evaluation, "read_benchmarks", aggregate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://offline"
    ) as client:
        response = await client.get(f"/api/v1/workspaces/{access.WORKSPACE}/evaluations/voice")
    assert response.status_code == {"none": 200, "logout": 401}.get(change, 403)
    assert ("cohorts" in response.json()) == (change == "none")
    assert refresh.await_count == (0 if change == "missing" else 1)
