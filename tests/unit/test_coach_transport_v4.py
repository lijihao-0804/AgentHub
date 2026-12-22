"""Loopback Coach HTTP with real framing/auth and a gated synthetic runtime."""

import asyncio
import json
import socket
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI

from apps.api import coach_auth, coach_turns
from apps.api.coach_boundary import CoachBoundary
from apps.api.routes import coach, coach_runs
from packages.agent_runtime.events import AgentEvent
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.http.request_id import RequestIdMiddleware
from tests.unit.test_coach_turns import case

__all__ = ["case"]
pytestmark = pytest.mark.asyncio


def _frame(c, sequence, kind, **payload):
    return AgentEvent(
        sequence=sequence,
        type=kind,
        request_id="local",
        timestamp=datetime.now(UTC),
        run_id=str(c.run.id),
        agent_version_id=str(c.version),
        payload=payload,
    )


@pytest_asyncio.fixture
async def wire(case, monkeypatch):
    c = case
    c.turn.sequence = 1
    token = uuid4().hex
    workspace = str(uuid4())
    for key, value in {
        "TOKEN": token,
        "ACTOR_ID": c.context.user_id,
        "WORKSPACE_ID": workspace,
        "AGENT_ID": str(c.access.agent_id),
    }.items():
        monkeypatch.setenv("AGENTHUB_COACH_" + key, value)
    context = WorkspaceExecutionContext(
        organization={
            "organization_id": str(uuid4()),
            "org_role": "MEMBER",
            "principal": {"request_id": "local", "trace_id": "local", "user_id": c.context.user_id},
        },
        workspace_id=workspace,
        workspace_role="DEVELOPER",
        permissions={"agent_run"},
    )
    monkeypatch.setattr(
        coach_auth.SqlAlchemyUserRepository, "get_by_id", AsyncMock(return_value=NS(is_active=True))
    )
    monkeypatch.setattr(
        coach_auth.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=NS(context=context)),
    )
    c.revoked = False

    async def require(context, **keys):
        if c.revoked or keys != coach.binding_keys(c.access, c.conversation):
            raise AgentHubError("THREAD_NOT_FOUND", "Missing", 404)
        return c.thread.id

    async def revoke(context, **keys):
        thread = await require(context, **keys)
        c.revoked = True
        return thread

    c.bindings.require.side_effect = require
    c.bindings.revoke = revoke
    for module in (coach, coach_runs):
        monkeypatch.setattr(module, "CoachBindings", coach_turns.CoachBindings)
        monkeypatch.setattr(module, "get_coach_runtime", coach_turns.get_coach_runtime)
    monkeypatch.setattr(coach, "reserve_request", AsyncMock())
    monkeypatch.setattr(coach, "active_coach_runs", AsyncMock(return_value=[c.run.id]))
    monkeypatch.setattr(coach_runs, "require_coach_run", coach_turns.require_coach_run)
    vars(c.run).update(
        status="RUNNING",
        execution_owner=None,
        total_tokens=None,
        total_input_tokens=None,
        total_output_tokens=None,
        model_step_count=1,
        tool_call_count=0,
        final_output="hidden",
        failure_code=None,
    )
    c.start, c.first, c.finish, c.closed = (asyncio.Event() for _ in range(4))
    c.runtime.stream_registry.get.return_value = None

    async def stream(*args, after_sequence=0, **kwargs):
        try:
            if not after_sequence and c.run.status == "RUNNING":
                await c.start.wait()
                yield _frame(c, 1, "run.started", status="RUNNING")
                await c.first.wait()
                await asyncio.sleep(0.05)
                yield _frame(c, 2, "message.delta", delta="首")
            await c.finish.wait()
            if c.run.status == "CANCELLED":
                yield _frame(c, 4, "run.cancelled", status="CANCELLED")
                yield _frame(c, 5, "message.delta", delta="late")
            else:
                c.run.status, c.run.final_output = "SUCCEEDED", "首字"
                yield _frame(c, 4, "run.completed", status="SUCCEEDED", output="首字")
        finally:
            c.closed.set()

    async def cancel(*args, **kwargs):
        c.run.status = "CANCELLED"
        c.finish.set()

    c.runtime.cancel = AsyncMock(side_effect=cancel)
    c.runtime.stream.side_effect = c.runtime.attach_stream.side_effect = stream
    c.runtime.open_stream = AsyncMock(return_value=NS(subscribe=stream))
    app = FastAPI()
    app.state.settings = c.args[0].app.state.settings
    app.state.db_session_factory = MagicMock()
    app.include_router(coach.router)
    app.include_router(coach_runs.router)
    install_error_handlers(app)
    app.add_middleware(CoachBoundary)
    app.add_middleware(RequestIdMiddleware)
    c.state = app.state
    c.path = f"/api/v1/coach/conversations/{c.conversation}"
    c.detail = f"{c.path}/runs/{c.run.id}"
    c.body = {"input_text": "question", "client_token": c.args[4]}
    config = uvicorn.Config(
        app,
        lifespan="off",
        ws="none",
        log_config=None,
        access_log=False,
        proxy_headers=False,
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    server.capture_signals = nullcontext
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        c.port = sock.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{c.port}",
                trust_env=False,
                timeout=2,
                headers={
                    "Authorization": "Bearer " + token,
                    "X-Coach-Subject": str(c.access.subject_id),
                },
            ) as c.client:
                yield c
        finally:
            c.start.set()
            c.first.set()
            c.finish.set()
            server.should_exit = True
            await task


async def _events(response):
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "text/event-stream"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"
    assert "content-encoding" not in response.headers
    async for line in response.aiter_lines():
        if line.startswith("event: "):
            kind = line[7:]
        elif line.startswith("data: "):
            event = json.loads(line[6:])
            assert event["type"] == kind
            yield event


def _identity(c):
    return {
        "X-AgentHub-Run-Id": str(c.run.id),
        "X-AgentHub-Turn-Id": str(c.turn.id),
        "X-AgentHub-Thread-Id": str(c.thread.id),
        "X-AgentHub-Agent-Version-Id": str(c.version),
    }


@pytest.mark.parametrize("fields", [{}, {"presentation": "interactive-v1"}])
async def test_first_text_before_finish_and_authoritative_readback(wire, fields):
    c = wire
    identity = _identity(c)
    async with c.client.stream("POST", c.path + "/turns/stream", json=c.body | fields) as response:
        for key, value in identity.items():
            assert response.headers.get_list(key) == [value]
        # No status round trip is needed to validate the first live delta.
        c.start.set()
        events = _events(response)
        assert (await anext(events))["type"] == "run.started"
        c.first.set()
        delta = await anext(events)
        assert delta["run_id"] == identity["X-AgentHub-Run-Id"]
        assert delta["agent_version_id"] == identity["X-AgentHub-Agent-Version-Id"]
        assert delta["payload"] == {"delta": "首"}
        assert c.run.status == "RUNNING"
        status = await c.client.get(c.detail)
        assert status.headers["cache-control"] == "no-store"
        assert status.json()["thread_id"] == str(c.thread.id)
        assert status.json()["agent_version_id"] == str(c.version)
        assert status.json()["final_output"] is None
        c.finish.set()
        assert [e["type"] async for e in events] == ["run.completed"]
    assert (await c.client.get(c.detail)).json()["final_output"] == "首字"
    async with c.client.stream("GET", c.detail + "/stream?after_sequence=2") as replay:
        assert [e["sequence"] async for e in _events(replay)] == [4]
    c.runtime.attach_stream.assert_called_once()
    # Re-post the original token after a publication change. The scoped
    # receipt and replay must still identify the original version.
    c.prepared.run = None
    c.service.resolve_agent_version.return_value = (c.thread, uuid4())
    async with c.client.stream("POST", c.path + "/turns/stream", json=c.body | fields) as retry:
        for key, value in identity.items():
            assert retry.headers.get_list(key) == [value]
        assert [e["sequence"] async for e in _events(retry)] == [4]
    assert c.runtime.attach_stream.call_count == 2
    assert c.runtime.stream.call_count + c.runtime.open_stream.await_count == 1
    assert not c.state.coach_subscriptions


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("field", ["thread_id", "thread_turn_id", "agent_version_id", "id"])
async def test_mismatched_run_has_no_identity_headers(wire, replay, field):
    c = wire
    if replay:
        c.prepared.run = None
    coach_turns.require_coach_run.return_value = NS(**(vars(c.run) | {field: uuid4()}))
    response = await c.client.post(c.path + "/turns/stream", json=c.body)
    assert response.status_code == 404
    assert not any(key in response.headers for key in _identity(c))
    c.runtime.stream.assert_not_called()
    c.runtime.open_stream.assert_not_called()
    c.runtime.attach_stream.assert_not_called()


async def test_cancel_is_idempotent_and_terminal_stops_delivery(wire):
    c = wire
    c.start.set()
    async with c.client.stream("POST", c.path + "/turns/stream", json=c.body) as response:
        events = _events(response)
        assert (await anext(events))["sequence"] == 1
        c.first.set()
        assert (await anext(events))["sequence"] == 2
        for _ in range(2):
            result = await c.client.post(c.detail + "/cancel")
            assert result.json()["status"] == "CANCELLED"
            assert result.json()["final_output"] is None
        c.runtime.cancel.assert_awaited_once()
        assert [e["type"] async for e in events] == ["run.cancelled"]
        assert c.closed.is_set()


async def test_revoke_while_waiting_stops_original_and_readback(wire):
    c = wire
    c.start.set()
    async with c.client.stream("POST", c.path + "/turns/stream", json=c.body) as response:
        events = _events(response)
        assert (await anext(events))["sequence"] == 1
        assert (await c.client.delete(c.path)).status_code == 204
        assert [e async for e in events] == []
    assert c.closed.is_set()
    assert not c.state.coach_subscriptions
    for path in (c.detail, c.detail + "/stream"):
        assert (await c.client.get(path)).status_code == 404
    assert (await c.client.post(c.detail + "/cancel")).status_code == 404
    c.runtime.cancel.assert_awaited_once()


async def test_auth_before_dispatch_and_readback(wire):
    c = wire
    for headers, status in [
        ({"Authorization": ""}, 401),
        ({"X-Coach-Subject": ""}, 400),
        ({"X-Coach-Subject": str(uuid4())}, 404),
    ]:
        response = await c.client.post(c.path + "/turns/stream", json=c.body, headers=headers)
        assert response.status_code == status
        assert not any(key in response.headers for key in _identity(c))
        assert (await c.client.get(c.detail, headers=headers)).status_code == status
        assert (await c.client.post(c.detail + "/cancel", headers=headers)).status_code == status
    c.runtime.cancel.assert_not_called()
    c.service.open_turn.assert_not_called()


async def test_revoke_interrupts_stalled_readback_recheck(wire):
    c = wire
    checking, stopped = asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        if coach_turns.require_coach_run.await_count == 1:
            return c.run
        checking.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    coach_turns.require_coach_run.side_effect = read
    async with c.client.stream("GET", c.detail + "/stream") as response:
        async with asyncio.timeout(2):
            await checking.wait()
            assert (await c.client.delete(c.path)).status_code == 204
            await stopped.wait()
            assert await response.aread() == b""
    assert not c.state.coach_subscriptions


async def test_disconnect_only_releases_subscription(wire):
    c = wire
    c.start.set()
    async with c.client.stream("POST", c.path + "/turns/stream", json=c.body) as response:
        assert (await anext(_events(response)))["sequence"] == 1
    async with asyncio.timeout(2):
        await c.closed.wait()
        while c.state.coach_subscriptions:
            await asyncio.sleep(0.01)
    assert not c.state.coach_preparations
    c.runtime.cancel.assert_not_called()
    assert (await c.client.get(c.detail)).json()["status"] == "RUNNING"
