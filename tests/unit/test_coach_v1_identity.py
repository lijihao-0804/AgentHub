"""Offline identity and revocation checks. SQLite does not simulate PG row locks."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.coach_boundary import CoachBoundary
from apps.api.coach_grant import verify_learning
from apps.api.coach_input import CoachTurn
from apps.api.coach_revocation import CoachStreamResponse, revoke_subscribers
from apps.api.routes import coach, coach_runs
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.threads.coach_binding import CoachBindings
from packages.threads.coach_models import CoachBinding
from scripts.coach_probe import _signed

pytestmark = pytest.mark.asyncio
BASE = "/api/v1/coach/conversations/"
RESOLVE = f"{BASE}{UUID(int=1)}/turns/resolve"


@pytest.mark.parametrize(
    ("method", "path", "extra"),
    [
        ("POST", RESOLVE, {}),
        *((method, RESOLVE, {}) for method in ("GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS")),
        ("POST", RESOLVE + "/", {}),
        ("POST", RESOLVE + "/stream", {}),
        ("POST", RESOLVE.replace("/turns/", "//turns/"), {}),
        ("POST", RESOLVE.replace("resolve", "Resolve"), {}),
        ("POST", BASE + str(UUID(int=0)) + "/turns/resolve", {}),
        ("POST", BASE + UUID(int=1).hex + "/turns/resolve", {}),
        ("POST", RESOLVE, {"root_path": "/api"}),
        ("POST", RESOLVE, {"raw_path": RESOLVE.replace("resolve", "%72esolve").encode()}),
    ],
)
async def test_resolve_only_exact_post(method, path, extra):
    app, send = AsyncMock(), AsyncMock()
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), **extra}
    await CoachBoundary(app)(scope, AsyncMock(), send)
    if method == "POST" and path == RESOLVE and not extra:
        app.assert_awaited_once()
        send.assert_not_awaited()
    else:
        app.assert_not_awaited()
        assert send.await_args_list[0].args[0]["status"] == 404


@pytest.fixture
def identity():
    context = WorkspaceExecutionContext(
        organization={
            "organization_id": str(uuid4()),
            "org_role": "MEMBER",
            "principal": {"request_id": "req", "trace_id": "trace", "user_id": str(uuid4())},
        },
        workspace_id=str(uuid4()),
        workspace_role="DEVELOPER",
        permissions={"agent_run"},
    )
    return context, {"subject_id": uuid4(), "conversation_id": uuid4(), "agent_id": uuid4()}


@pytest.fixture
def store():
    engine = create_engine("sqlite://")
    CoachBinding.__table__.create(engine)
    queries = []

    @asynccontextmanager
    async def factory():
        with Session(engine) as db, db.begin():

            @event.listens_for(db, "do_orm_execute")
            def capture(state):
                if state.is_select:
                    queries.append(str(state.statement.compile(dialect=postgresql.dialect())))

            yield SimpleNamespace(get=AsyncMock(wraps=db.get), scalar=AsyncMock(wraps=db.scalar))

    factory.begin = factory
    try:
        yield factory, queries
    finally:
        engine.dispose()


async def _hidden(operation):
    with pytest.raises(AgentHubError) as error:
        await operation
    assert (error.value.status_code, error.value.code) == (404, "THREAD_NOT_FOUND")


async def test_foreign_revoke_cannot_lock_owner_row(store, identity):
    factory, queries = store
    bindings = CoachBindings(factory)
    context, keys = identity
    thread = await bindings.reserve(context, **keys)
    await _hidden(bindings.revoke(context, **(keys | {"subject_id": uuid4()})))
    where = queries[-1].split("WHERE", 1)[1]
    assert "FOR UPDATE" in where
    for column in ("workspace_id", "conversation_id", "actor_id", "subject_id", "agent_id"):
        assert f"coach_bindings.{column} =" in where
    assert await bindings.require(context, **keys) == thread


async def test_freeze_and_rebind_across_two_users_and_sibling_conversations(store, identity):
    bindings = CoachBindings(store[0])
    context, alice = identity
    bob = alice | {"subject_id": uuid4(), "conversation_id": uuid4()}
    sibling = alice | {"conversation_id": uuid4()}
    original, other, same_user = [
        await bindings.reserve(context, **key) for key in (alice, bob, sibling)
    ]
    impostor = alice | {"subject_id": bob["subject_id"]}
    for operation in (bindings.require, bindings.reserve, bindings.revoke):
        await _hidden(operation(context, **impostor))
    assert await bindings.require(context, **alice) == original
    for _ in range(2):
        assert await bindings.revoke(context, **alice) == original
        await _hidden(bindings.revoke(context, **impostor))
        for key in (alice, impostor):
            await _hidden(bindings.reserve(context, **key))
            await _hidden(bindings.require(context, **key))
    fresh = await bindings.reserve(context, **(alice | {"conversation_id": uuid4()}))
    assert len({original, other, same_user, fresh}) == 4
    assert await bindings.require(context, **bob) == other
    assert await bindings.require(context, **sibling) == same_user


async def test_valid_signature_cannot_survive_revocation_or_move_to_new_binding(
    store, identity, monkeypatch
):
    factory, _ = store
    bindings = CoachBindings(factory)
    context, original = identity
    access = CoachAccess(context, original["subject_id"], original["agent_id"])
    old = original["conversation_id"]
    await bindings.reserve(context, **original)
    await bindings.revoke(context, **original)
    fresh = uuid4()
    await bindings.reserve(context, **(original | {"conversation_id": fresh}))
    secret = uuid4().hex
    monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", secret)
    facts = {"progress": {"problem_id": 146, "rounds": 1, "submits": 2, "ac_submits": 1}}
    body = {"client_token": uuid4().hex, "input_text": "Review my progress"}
    signed = _signed(secret, str(access.subject_id), str(old), body, facts)
    turn = CoachTurn.model_validate(signed)
    assert (
        verify_learning(
            turn.learning_context,
            subject_id=access.subject_id,
            conversation_id=old,
            client_token=turn.client_token,
            problem_id=None,
        )
        == facts
    )
    app = FastAPI()
    app.state.db_session_factory = factory
    request = Request({"type": "http", "app": app})
    reserve, submit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coach, "reserve_request", reserve)
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    await _hidden(coach.stream_turn(old, turn, request, access))
    with pytest.raises(AgentHubError) as error:
        await coach.stream_turn(fresh, turn, request, access)
    assert (error.value.status_code, error.value.code) == (403, "FORBIDDEN")
    reserve.assert_not_awaited()
    submit.assert_not_awaited()


@pytest.mark.parametrize("field", ["subject_id", "conversation_id", "agent_id", "origin"])
async def test_invalid_identity_cannot_reserve_read_or_freeze(identity, field):
    factory = Mock()
    bindings = CoachBindings(factory)
    context, keys = identity
    if field == "origin":
        context = context.model_copy(update={"execution_origin": "EVALUATION"})
    else:
        keys[field] = UUID(int=0)
    for operation in (bindings.reserve, bindings.require, bindings.revoke):
        await _hidden(operation(context, **keys))
    assert not factory.mock_calls


@pytest.mark.parametrize("target", ["owner", "foreign", "sibling"])
async def test_revocation_while_run_read_is_in_flight(store, identity, monkeypatch, target):
    factory, _ = store
    context, keys = identity
    thread = await CoachBindings(factory).reserve(context, **keys)
    path = BASE + str(keys["conversation_id"])
    app = FastAPI()
    app.add_middleware(CoachBoundary)
    app.state.db_session_factory = factory
    app.include_router(coach.router)
    app.include_router(coach_runs.router)
    install_error_handlers(app)
    access = CoachAccess(context, keys["subject_id"], keys["agent_id"])
    app.dependency_overrides[coach_access] = lambda: access
    delete_path = BASE + str(keys["conversation_id"]).upper()
    if target == "sibling":
        sibling = keys | {"conversation_id": uuid4()}
        await CoachBindings(factory).reserve(context, **sibling)
        delete_path = BASE + str(sibling["conversation_id"])
    started, release = asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(
            id=kwargs["run_id"],
            status="SUCCEEDED",
            thread_id=thread,
            agent_version_id=uuid4(),
            total_tokens=3,
            total_input_tokens=2,
            total_output_tokens=1,
            model_step_count=1,
            tool_call_count=0,
            final_output="private-marker",
            failure_code=None,
        )

    monkeypatch.setattr(coach_runs, "require_coach_run", read)
    monkeypatch.setattr(coach, "active_coach_runs", AsyncMock(return_value=[]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async with asyncio.timeout(3):
            task = asyncio.create_task(client.get(f"{path}/runs/{uuid4()}"))
            try:
                await started.wait()
                if target == "foreign":
                    access = CoachAccess(context, uuid4(), keys["agent_id"])
                result = await client.delete(delete_path)
                assert result.status_code == (404 if target == "foreign" else 204)
            finally:
                release.set()
                response = await task
    if target == "owner":
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "THREAD_NOT_FOUND"
        assert "private-marker" not in response.text
    else:
        assert response.status_code == 200
        assert response.json()["final_output"] == "private-marker"


async def test_revoke_after_binding_check_before_provider_read():
    settings = SimpleNamespace(sse_heartbeat_seconds=60)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
    thread = uuid4()
    close = AsyncMock()
    dispatch = Mock()

    async def check():
        asyncio.get_running_loop().call_soon(revoke_subscribers, request, thread)

    async def events():
        dispatch()
        yield

    response = CoachStreamResponse(request, thread, events(), check, on_unstarted=close)
    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), AsyncMock())
    dispatch.assert_not_called()
    close.assert_awaited_once_with()
    assert not request.app.state.coach_subscriptions


async def test_revoke_closes_stalled_subscription_without_next_provider_event():
    settings = SimpleNamespace(sse_heartbeat_seconds=60)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)))
    thread = uuid4()
    started, closed = asyncio.Event(), asyncio.Event()

    async def stalled():
        try:
            started.set()
            await asyncio.Event().wait()
            yield
        finally:
            closed.set()

    response = CoachStreamResponse(request, thread, stalled(), AsyncMock())
    send = AsyncMock()
    async with asyncio.timeout(1):
        task = asyncio.create_task(
            response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), send)
        )
        await started.wait()
        revoke_subscribers(request, uuid4())
        assert not closed.is_set()
        revoke_subscribers(request, thread)
        await task
    assert closed.is_set()
    assert not request.app.state.coach_subscriptions
    assert [call.args[0].get("body") for call in send.await_args_list] == [None, b""]
