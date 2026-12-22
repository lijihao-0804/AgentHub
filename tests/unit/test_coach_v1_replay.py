"""Coach recovery, with an in-memory SQL store and scripted ASGI disconnects."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from apps.api import coach_turns
from packages.agent_runtime.coach_scope import active_coach_runs, resolve_coach_turn
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.runtime_service import AgentRunService
from packages.agent_runtime.streaming.event_store import RunEventRecorder
from packages.agent_runtime.turn_material import current_turn_material
from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest, reserve_request
from packages.threads.models import AgentThread, ThreadTurn
from tests.unit.test_coach_runs import api
from tests.unit.test_coach_turns import case

__all__ = ["api", "case"]


@pytest.fixture
def store():
    # As in test_coach_scope, omit PG defaults/FKs so corrupt links are testable.
    engine = create_engine("sqlite://")
    metadata = MetaData()
    models = (AgentRun, AgentThread, ThreadTurn, AgentVersion, CoachRequest, CoachBinding)
    tables = {
        model: Table(
            model.__tablename__,
            metadata,
            *(
                Column(
                    c.name,
                    JSON() if isinstance(c.type, JSONB) else c.type,
                    primary_key=c.primary_key,
                )
                for c in model.__table__.columns
            ),
        )
        for model in models
    }
    metadata.create_all(engine)

    @asynccontextmanager
    async def factory():
        with Session(engine, expire_on_commit=False) as session, session.begin():
            yield SimpleNamespace(
                execute=AsyncMock(side_effect=session.execute),
                scalar=AsyncMock(side_effect=session.scalar),
                scalars=AsyncMock(side_effect=session.scalars),
            )

    factory.begin = factory
    workspace, actor, thread, turn, agent, version, run = (uuid4() for _ in range(7))
    context = SimpleNamespace(
        workspace_id=str(workspace), user_id=str(actor), execution_origin="API"
    )
    token = uuid4().hex
    rows = {
        AgentThread: dict(id=thread, created_by=actor, agent_id=agent),
        AgentVersion: dict(id=version, agent_id=agent, resolved_spec_hash="a" * 64),
        AgentRun: dict(
            id=run,
            thread_id=thread,
            thread_turn_id=turn,
            created_by=actor,
            agent_version_id=version,
            resolved_spec_hash="a" * 64,
            is_evaluation=False,
            input_text="question",
            status="RUNNING",
        ),
        ThreadTurn: dict(
            id=turn,
            thread_id=thread,
            agent_version_id=version,
            agent_run_id=run,
            client_token=token,
            user_input="question",
            legacy_recovery_required=False,
        ),
        CoachRequest: dict(thread_id=thread, client_token=token, digest="b" * 64),
        CoachBinding: dict(
            conversation_id=uuid4(),
            thread_id=thread,
            subject_id=uuid4(),
            agent_id=agent,
            actor_id=actor,
        ),
    }
    with engine.begin() as connection:
        for model, row in rows.items():
            row["workspace_id"] = workspace
            connection.execute(tables[model].insert(), row)
    yield SimpleNamespace(
        factory=factory,
        context=context,
        rows=rows,
        tables=tables,
        engine=engine,
        run=run,
        turn=turn,
        token=token,
        keys=dict(thread_id=thread, agent_id=agent),
    )
    engine.dispose()


@pytest.mark.asyncio
async def test_missing_reservation_cannot_be_reconstructed_from_turn_text(store):
    s = store
    with s.engine.begin() as db:
        db.execute(s.tables[CoachRequest].delete())
    key = dict(thread_id=s.keys["thread_id"], client_token=s.token)
    with pytest.raises(AgentHubError) as rejected:
        await reserve_request(s.factory, s.context, **key, digest="b" * 64)
    assert rejected.value.status_code == 409
    key["client_token"] = uuid4().hex
    for _ in range(2):
        await reserve_request(s.factory, s.context, **key, digest="c" * 64)
    with pytest.raises(AgentHubError) as conflict:
        await reserve_request(s.factory, s.context, **key, digest="d" * 64)
    assert conflict.value.status_code == 409
    with s.engine.connect() as db:
        assert db.execute(select(CoachRequest.client_token, CoachRequest.digest)).all() == [
            (key["client_token"], "c" * 64)
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["revoked", "reservation", "hash", "ambiguous", "binding"])
async def test_resolve_and_http_read_share_live_scope(store, fault):
    s = store

    async def resolve(token):
        return await resolve_coach_turn(s.factory, s.context, **s.keys, client_token=token)

    async def read():
        return await coach_turns.require_coach_run(s.factory, s.context, **s.keys, run_id=s.run)

    assert await resolve(s.token) == (s.run, s.turn)
    assert (await read()).id == s.run
    with pytest.raises(AgentHubError, match="not found"):
        await resolve(uuid4().hex)
    with s.engine.begin() as db:
        if fault == "revoked":
            db.execute(s.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
        elif fault == "reservation":
            db.execute(s.tables[CoachRequest].update().values(client_token=uuid4().hex))
        elif fault == "hash":
            db.execute(s.tables[AgentRun].update().values(resolved_spec_hash="c" * 64))
        elif fault == "binding":
            db.execute(s.tables[CoachBinding].update().values(actor_id=uuid4()))
        else:
            db.execute(
                s.tables[ThreadTurn].insert(),
                {
                    **s.rows[ThreadTurn],
                    "id": uuid4(),
                    "thread_id": uuid4(),
                    "client_token": uuid4().hex,
                },
            )
    for lookup in (lambda: resolve(s.token), read):
        with pytest.raises(AgentHubError) as denied:
            await lookup()
        assert (denied.value.status_code, denied.value.code) == (404, "AGENT_RUN_NOT_FOUND")


@pytest.mark.asyncio
async def test_incomplete_preparation_does_not_block_revocation_of_proven_run(store):
    s = store
    assert not await active_coach_runs(s.factory, s.context, **s.keys)
    with s.engine.begin() as db:
        db.execute(s.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
        db.execute(
            s.tables[AgentRun].insert(),
            {**s.rows[AgentRun], "id": uuid4(), "thread_turn_id": uuid4()},
        )
    assert await active_coach_runs(s.factory, s.context, **s.keys) == [s.run]
    with s.engine.begin() as db:
        db.execute(s.tables[CoachRequest].delete())
    assert not await active_coach_runs(s.factory, s.context, **s.keys)


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_revocation_between_prepare_and_attach_needs_independent_proof(
    case, monkeypatch, revoked
):
    denied = AgentHubError("AGENT_RUN_NOT_FOUND", "Missing.", 404)
    coach_turns.require_coach_run.side_effect = denied
    lookup = AsyncMock(return_value=[case.run.id] if revoked else [])
    monkeypatch.setattr(coach_turns.coach_scope, "active_coach_runs", lookup)
    with pytest.raises(AgentHubError) as caught:
        await coach_turns.submit_coach_turn(*case.args)
    assert caught.value is denied
    case.runtime.stream.assert_not_called()
    assert case.runtime.close_unstarted_stream.await_count == int(revoked)


def _event(run, sequence, text):
    return AgentEvent(
        type="message.delta",
        run_id=str(run.id),
        agent_version_id=str(run.agent_version_id),
        request_id="req",
        sequence=sequence,
        timestamp=datetime.now(UTC),
        payload={"delta": text},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("winner", ["headers_lost", "both_lost", "finished", "claimed", "hub"])
async def test_same_key_before_claim_and_first_read(case, winner):
    c = case
    c.run.status = "RUNNING"
    c.run.execution_owner = None
    c.runtime.stream_registry.get.return_value = None
    produced = []

    async def produce(*args, **kwargs):
        produced.append(kwargs["prepared_run"].id)
        yield _event(c.run, 1, "live")

    async def attach(*args, **kwargs):
        assert kwargs["run_id"] == c.run.id
        yield _event(c.run, 3, "replay")

    c.runtime.stream.side_effect = produce
    c.runtime.attach_stream.side_effect = attach
    first, second = await asyncio.gather(
        *(coach_turns.submit_coach_turn(*c.args) for _ in range(2))
    )
    for response in (first, second):
        assert UUID(response.headers["X-AgentHub-Run-Id"]) == c.run.id
        assert UUID(response.headers["X-AgentHub-Turn-Id"]) == c.turn.id
    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    sent = []

    async def drop(response):
        with pytest.raises(RuntimeError, match="lost"):
            await response(scope, AsyncMock(), AsyncMock(side_effect=RuntimeError("lost")))

    async def consume(response):
        async def send(message):
            sent.append(message.get("body", b""))

        await response(scope, AsyncMock(), send)

    if winner in {"headers_lost", "both_lost"}:
        await drop(first)
        c.runtime.close_unstarted_stream.assert_not_awaited()
    else:
        await consume(first)
        if winner == "finished":
            c.run.status = "SUCCEEDED"
        elif winner == "claimed":
            c.run.execution_owner = "winner"
        else:
            c.runtime.stream_registry.get.return_value = object()
    if winner == "both_lost":
        await drop(second)
        c.runtime.close_unstarted_stream.assert_awaited_once_with(c.context, run_id=c.run.id)
        assert not produced
    else:
        await consume(second)
        c.runtime.close_unstarted_stream.assert_not_awaited()
        assert produced == [c.run.id]
        assert b"live" in b"".join(sent)
        assert (b"replay" in b"".join(sent)) == (winner != "headers_lost")
    assert not c.args[0].app.state.coach_preparations


@pytest.mark.asyncio
async def test_first_body_lost_and_same_key_reconnect_to_real_hub(case, monkeypatch):
    c = case
    c.context.workspace_id = str(uuid4())
    c.context.permissions = {"agent_run"}
    c.context.request_id = "test"
    c.run.status = "RUNNING"
    c.run.execution_owner = None
    runtime = AgentRunService(None)
    coach_turns.get_coach_runtime.return_value = runtime
    monkeypatch.setattr(RunEventRecorder, "_mark_completeness", AsyncMock())
    runtime._run_stopped_publishing = AsyncMock(return_value=True)
    reattached = asyncio.Event()
    materials = []

    async def produce(context, run, version, queue, emitter, holder):
        materials.append(current_turn_material().text)
        await queue.put(_event(run, 1, "first"))
        await reattached.wait()
        await queue.put(_event(run, 2, "second"))
        await queue.put(None)

    async def replay(**kwargs):
        assert kwargs["run_id"] == c.run.id
        assert current_turn_material() is None
        reattached.set()
        return []

    runtime._produce_stream = produce
    runtime.event_reader.read_after = replay
    first, second = await asyncio.gather(
        *(coach_turns.submit_coach_turn(*c.args, material_text="private") for _ in range(2))
    )
    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    sent = []

    async def send(message):
        body = message.get("body", b"")
        if b"first" in body:
            raise RuntimeError("body lost")
        sent.append(body)

    async with asyncio.timeout(3):
        with pytest.raises(RuntimeError, match="body lost"):
            await first(scope, AsyncMock(), send)
        hub = runtime.stream_registry.get(c.run.id)
        assert hub is not None and hub.subscriber_count == 0
        await second(scope, AsyncMock(), send)
        await hub.wait_closed()
    assert b"second" in b"".join(sent)
    assert materials == ["private"]
    assert not c.args[0].app.state.coach_preparations
    assert not runtime.stream_registry


@pytest.mark.parametrize(
    "fault", ["thread", "turn", "version", "run_id", "agent_version_id", "sequence"]
)
def test_follow_rechecks_ownership_and_drops_inconsistent_frames(api, fault):
    if fault == "thread":
        api.calls.binding.side_effect = [api.run.thread_id, uuid4()]
    if fault in {"turn", "version"}:
        changed = AgentRun(
            id=api.run.id, thread_id=api.run.thread_id, agent_version_id=api.run.agent_version_id
        )
        setattr(changed, "thread_turn_id" if fault == "turn" else "agent_version_id", uuid4())
        api.calls.scope.side_effect = [api.run, changed]

    async def events():
        yield _event(api.run, 6, "first")
        event = _event(api.run, 7, "hidden")
        if fault in {"run_id", "agent_version_id", "sequence"}:
            setattr(event, fault, 6 if fault == "sequence" else str(uuid4()))
        yield event
        yield _event(api.run, 8, "hidden")

    api.calls.runtime.return_value.attach_stream.return_value = events()
    result = api.client.get(api.path + "/stream?after_sequence=4")
    assert result.status_code == 200
    assert ("first" in result.text) == (fault not in {"thread", "turn", "version"})
    assert "hidden" not in result.text


def test_cursor_must_fit_event_column(api):
    assert api.client.get(api.path + "/stream?after_sequence=2147483648").status_code == 422
    api.calls.runtime.assert_not_called()


@pytest.mark.parametrize("status", ["SUCCEEDED", "CANCELLED", "FAILED", "NEEDS_ATTENTION"])
def test_cancel_replay_preserves_final_state(api, status):
    api.run.status = status
    response = api.client.post(api.path + "/cancel")
    assert response.json()["status"] == status
    api.calls.runtime.assert_not_called()


@pytest.mark.parametrize("owner", [None, "active"])
def test_cancel_after_lost_headers_uses_lease_and_reports_persisted_status(api, owner):
    api.run.status = "CANCEL_REQUESTED"
    api.run.execution_owner = owner
    runtime = api.calls.runtime.return_value

    async def close(context, *, run_id):
        assert run_id == api.run.id
        api.run.status = "CANCELLED"

    runtime.close_unstarted_stream = AsyncMock(side_effect=close)
    response = api.client.post(api.path + "/cancel")
    assert response.json()["status"] == ("CANCEL_REQUESTED" if owner else "CANCELLED")
    assert runtime.close_unstarted_stream.await_count == int(owner is None)
    runtime.cancel.assert_not_awaited()
