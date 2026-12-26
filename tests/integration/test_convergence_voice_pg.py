"""TODO04: isolated migrated PostgreSQL, two pools and no speech provider."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request, WebSocket
from sqlalchemy import func, select, update

from apps.api.coach_revocation import revoke_subscribers
from apps.api.coach_version import require_coach_version
from apps.api.routes import voice_evaluation
from apps.api.routes.voice import Media
from apps.api.voice_access import authorize_voice, recheck_delivery, recheck_voice, watch_voice
from packages.agent_runtime.models import AgentVersion
from packages.control_plane.models import AuthSession, User, WorkspaceMembership
from packages.core.auth.security import issue_access_token
from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.http.request_id import RequestIdMiddleware
from packages.threads.coach_binding import CoachBindings
from packages.threads.service import ThreadService
from packages.voice.ledger import VoiceLedger
from tests.integration.test_handoff_lifecycle import member
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_thread_history_m3 import TEST_DATABASE_URL, db_factory

__all__ = ["db_factory"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest_asyncio.fixture
async def workers(db_factory, monkeypatch):
    async with db_factory() as session:
        base = await _seed(session, label=uuid4().hex)
    actor, context = await member(db_factory, base)
    version = base["version"]
    token, subject = uuid4().hex, uuid4()
    monkeypatch.setenv("AGENTHUB_VOICE_ENABLED", "1")
    for name, value in {
        "TOKEN": token,
        "WORKSPACE_ID": version.workspace_id,
        "ACTOR_ID": actor.id,
        "AGENT_ID": version.agent_id,
        "VERSION_ID": version.id,
        "SPEC_HASH": version.resolved_spec_hash,
    }.items():
        monkeypatch.setenv("AGENTHUB_COACH_" + name, str(value))

    reader, writer = FastAPI(), FastAPI()
    reader.state.db_session_factory = db_factory
    engine, remote = create_database(db_factory.kw["bind"].url, pool_size=1, max_overflow=0)
    writer.state.db_session_factory = remote

    def socket(conversation, *, identity=subject, key=None, app=reader):
        path = f"/api/v1/coach/conversations/{conversation}/voice"
        headers = [
            (b"authorization", f"Bearer {token}".encode()),
            (b"x-voice-request", (key or uuid4().hex).encode()),
        ]
        if identity is not None:
            headers.append((b"x-coach-subject", str(identity).encode()))
        return WebSocket(
            dict(
                type="websocket",
                app=app,
                path=path,
                raw_path=path.encode(),
                headers=headers,
                query_string=b"",
            ),
            AsyncMock(),
            AsyncMock(),
        )

    async def bind():
        keys = dict(subject_id=subject, agent_id=version.agent_id, conversation_id=uuid4())
        thread = await CoachBindings(remote).reserve(context, **keys)
        await ThreadService(remote, coach_only=True).create_thread(
            context, agent_id=version.agent_id, thread_id=thread, title="Synthetic voice"
        )
        return keys

    try:
        async with db_factory() as a, remote() as b:
            assert await a.scalar(select(func.pg_backend_pid())) != await b.scalar(
                select(func.pg_backend_pid())
            )
        keys = await bind()
        ws = socket(keys["conversation_id"])
        grant = await authorize_voice(ws, keys["conversation_id"])
        assert grant.agent_version_id == version.id
        assert grant.access.context.user_id == str(actor.id)
        yield SimpleNamespace(
            reader=reader,
            writer=writer,
            local=db_factory,
            remote=remote,
            version=version,
            actor=actor.id,
            owner=base["user"].id,
            socket=socket,
            ws=ws,
            grant=grant,
            keys=keys,
            context=context,
            bind=bind,
        )
    finally:
        await engine.dispose()


async def _denied(operation, *statuses):
    with pytest.raises(AgentHubError) as exc:
        await operation
    assert exc.value.status_code in statuses
    return exc.value.code


async def _revoke(w):
    thread = await CoachBindings(w.remote).revoke(w.context, **w.keys)
    assert thread == w.grant.thread_id
    revoke_subscribers(Request({"type": "http", "app": w.writer}), thread)


async def test_remote_revoke_ends_one_conversation_only(workers, record_property):
    w = workers
    grant = w.grant
    other = (await w.bind())["conversation_id"]
    other_ws = w.socket(other)
    other_grant = await authorize_voice(other_ws, other)
    assert other_grant.thread_id != grant.thread_id
    await recheck_delivery(w.ws, grant)
    await recheck_voice(w.ws, grant)
    async with watch_voice(w.ws, grant) as stop:
        assert not stop.is_set()
        await _revoke(w)
        committed = asyncio.get_running_loop().time()
        assert w.writer.state.coach_subscriptions == {}
        await asyncio.wait_for(stop.wait(), timeout=5)
        record_property(
            "remote_revoke_observed_ms",
            round((asyncio.get_running_loop().time() - committed) * 1000, 2),
        )
    assert not w.reader.state.coach_subscriptions
    await _denied(recheck_delivery(w.ws, grant), 403, 404)
    await _denied(recheck_voice(w.ws, grant), 404)
    for key in (grant.request_key, uuid4().hex):
        retry = w.socket(grant.conversation_id, key=key, app=w.writer)
        await _denied(authorize_voice(retry, grant.conversation_id), 404)
    await recheck_voice(other_ws, other_grant)
    await recheck_delivery(other_ws, other_grant)


async def test_socket_subject_and_real_service_actor_cannot_substitute(workers, monkeypatch):
    w = workers
    cid = w.grant.conversation_id
    await _denied(authorize_voice(w.socket(cid, identity=None), cid), 400)
    await _denied(authorize_voice(w.socket(cid, identity=uuid4()), cid), 404)
    sibling = w.socket(cid, key=w.grant.request_key, app=w.writer)
    sibling_grant = await authorize_voice(sibling, cid)
    await _denied(recheck_delivery(sibling, w.grant), 403)
    await recheck_delivery(sibling, sibling_grant)
    # Even a real organization owner cannot inherit the developer's binding.
    with monkeypatch.context() as patch:
        patch.setenv("AGENTHUB_COACH_ACTOR_ID", str(w.owner))
        await _denied(authorize_voice(w.socket(cid), cid), 404)
        await _denied(recheck_delivery(w.ws, w.grant), 403)
    await recheck_voice(w.ws, w.grant)


async def test_republication_requires_new_grant_even_for_identical_spec(workers, monkeypatch):
    w = workers
    old = w.version
    new = AgentVersion(
        workspace_id=old.workspace_id,
        agent_id=old.agent_id,
        version_number=old.version_number + 1,
        spec_schema_version=old.spec_schema_version,
        resolved_spec=old.resolved_spec,
        resolved_spec_hash=old.resolved_spec_hash,
        created_by=w.owner,
    )
    async with w.remote.begin() as session:
        session.add(new)
    assert new.id != w.grant.agent_version_id
    # The pin check identifies the mismatch internally. Voice masks all 5xx errors.
    code = await _denied(require_coach_version(w.local, w.grant.access, new.id), 503)
    assert code == "COACH_NOT_CONFIGURED"
    assert await _denied(recheck_voice(w.ws, w.grant), 503) == "VOICE_UNAVAILABLE"
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(new.id))
    await _denied(recheck_voice(w.ws, w.grant), 403)
    cid = w.grant.conversation_id
    assert (await authorize_voice(w.socket(cid), cid)).agent_version_id == new.id


@pytest.mark.parametrize("change", ["viewer", "inactive", "binding"])
async def test_no_next_audio_or_final_after_commit(workers, change):
    w = workers
    w.ws.send_bytes = AsyncMock()
    w.ws.send_json = AsyncMock()
    media = Media(w.ws, w.grant, asyncio.Event())
    media.committed = media.started
    try:
        await media.emit(b"\x01\x00")
        if change == "binding":
            await _revoke(w)
        else:
            async with w.remote.begin() as session:
                if change == "viewer":
                    await session.execute(
                        update(WorkspaceMembership)
                        .where(
                            WorkspaceMembership.user_id == w.actor,
                            WorkspaceMembership.workspace_id == w.version.workspace_id,
                        )
                        .values(role="VIEWER")
                    )
                else:
                    await session.execute(
                        update(User).where(User.id == w.actor).values(is_active=False)
                    )
        # Exercise final authorization independently of the failed PCM latch.
        final = Media(w.ws, w.grant, asyncio.Event())
        try:
            await _denied(final.deliver_done("not delivered"), 403, 404)
        finally:
            await final.aclose()
        await _denied(media.emit(b"\x02\x00"), 403, 404)
        assert media.output_size == 2 and media.denied.is_set()
        w.ws.send_bytes.assert_awaited_once_with(b"\x01\x00")
        w.ws.send_json.assert_not_awaited()
        cid = w.grant.conversation_id
        await _denied(authorize_voice(w.socket(cid), cid), 403, 404)
    finally:
        await media.aclose()


@pytest.mark.parametrize("terminal", [False, True], ids=["pcm", "done"])
async def test_remote_commit_interrupts_blocked_transport(workers, terminal, record_property):
    w = workers
    entered, cancelled = asyncio.Event(), asyncio.Event()
    delivered = []

    async def blocked(payload):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        delivered.append(payload)

    w.ws.send_bytes = blocked
    w.ws.send_json = blocked
    # No watch_voice or shared listener: only the stalled send's durable read
    # can invalidate this handoff before the ordinary four-second timeout.
    media = Media(w.ws, w.grant, asyncio.Event())
    media.committed = media.started
    operation = media.deliver_done("simulation") if terminal else media.emit(b"\x01\x00")
    pending = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await _revoke(w)
        committed = asyncio.get_running_loop().time()
        await _denied(asyncio.wait_for(pending, timeout=3), 403)
        record_property(
            "blocked_send_denial_ms",
            round((asyncio.get_running_loop().time() - committed) * 1000, 2),
        )
        assert cancelled.is_set() and media.denied.is_set()
        assert not delivered and media.output_size == 0
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await media.aclose()


async def test_disconnected_request_cannot_be_reserved_on_second_worker(workers):
    w = workers
    grant = w.grant
    args = dict(
        workspace_id=w.version.workspace_id,
        subject_id=grant.access.subject_id,
        conversation_id=grant.conversation_id,
        thread_id=grant.thread_id,
        agent_version_id=grant.agent_version_id,
        request_key=grant.request_key,
        profile_hash="a" * 64,
        cap_cny=Decimal("999999"),
        subject_cap_cny=Decimal("1"),
        reserve_cny=Decimal("0.1"),
    )
    ledger = VoiceLedger(w.local)
    turn = await ledger.reserve(**args)
    assert (
        await ledger.finish(
            turn, status="CANCELLED", metrics={"failure_code": "disconnect"}, estimated_cny=None
        )
        == "CANCELLED"
    )
    other = VoiceLedger(w.remote)
    assert await _denied(other.reserve(**args), 409) == "VOICE_DUPLICATE"
    fresh = await other.reserve(**(args | {"request_key": uuid4().hex}))
    assert fresh != turn
    assert await other.abort_setup(fresh) == "CANCELLED"


async def test_logout_during_voice_summary_only_invalidates_one_family(workers, monkeypatch):
    w = workers
    app = w.reader
    app.state.settings = Settings(_env_file=None, testing=True, auth_jwt_secret=uuid4().hex * 2)
    app.add_middleware(RequestIdMiddleware, request_id_header=app.state.settings.request_id_header)
    install_error_handlers(app)
    app.include_router(voice_evaluation.router)
    families = (uuid4(), uuid4())
    async with w.remote.begin() as session:
        for family in families:
            session.add(
                AuthSession(
                    user_id=w.actor,
                    family_id=family,
                    token_hash=uuid4().hex * 2,
                    expires_at=datetime.now(UTC) + timedelta(minutes=10),
                )
            )
    headers = []
    for family in families:
        token = issue_access_token(w.actor, app.state.settings, family_id=family)
        headers.append({"Authorization": f"Bearer {token}"})
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def pause_benchmark_read(workspace_id):
        assert workspace_id == w.version.workspace_id
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)
        return []

    monkeypatch.setattr(voice_evaluation, "read_benchmarks", pause_benchmark_read)
    path = f"/api/v1/workspaces/{w.version.workspace_id}/evaluations/voice"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        async with asyncio.TaskGroup() as group:
            pending = group.create_task(client.get(path, headers=headers[0]))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                async with w.remote.begin() as session:
                    await session.execute(
                        update(AuthSession)
                        .where(AuthSession.user_id == w.actor, AuthSession.family_id == families[0])
                        .values(revoked_at=datetime.now(UTC))
                    )
            finally:
                release.set()
        denied = pending.result()
        assert denied.status_code == 401 and "cohorts" not in denied.json()
        error = denied.json()["error"]
        assert error["code"] == "ACCESS_TOKEN_REVOKED"
        assert error["request_id"] == denied.headers[app.state.settings.request_id_header]
        assert (await client.get(path, headers=headers[0])).status_code == 401
        allowed = await client.get(path, headers=headers[1])
        assert allowed.status_code == 200 and "cohorts" in allowed.json()
