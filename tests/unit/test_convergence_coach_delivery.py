"""Exercise delivery-time SQL and real ASGI framing without network or service fixtures."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Column, MetaData, Table

from apps.api import coach_revocation
from apps.api.coach_boundary import CoachBoundary
from apps.api.coach_revocation import CoachStreamResponse, pin_delivery
from apps.api.coach_turns import coach_events, submit_coach_turn
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.models import AgentRun
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.threads.service import PreparedTurnRun
from tests.unit.test_coach_presentation_read import site, store
from tests.unit.test_coach_turns import case

__all__ = ["case", "site", "store"]
pytestmark = pytest.mark.asyncio


def _install(site):
    s = site.store
    org = UUID(site.access.context.organization.organization_id)
    owner = s.rows[CoachBinding]
    actor, workspace = owner["actor_id"], owner["workspace_id"]
    rows = {
        User: dict(id=actor, is_active=True),
        Workspace: dict(id=workspace, organization_id=org),
        OrganizationMembership: dict(organization_id=org, user_id=actor, role="MEMBER"),
        WorkspaceMembership: dict(
            workspace_id=workspace, organization_id=org, user_id=actor, role="DEVELOPER"
        ),
    }
    with s.engine.begin() as db:
        for model, data in rows.items():
            table = Table(
                model.__tablename__,
                MetaData(),
                *(Column(key, model.__table__.c[key].type) for key in data),
            )
            table.create(db)
            db.execute(table.insert(), data)
            s.tables[model] = table
    site.app.state.dedicated_coach = True
    request = Request({"type": "http", "app": site.app})
    pin_delivery(
        request,
        site.access,
        owner["conversation_id"],
        owner["thread_id"],
        run_id=s.run,
        turn_id=s.turn,
        version_id=s.rows[AgentRun]["agent_version_id"],
    )
    return request


def _frame(s, sequence, kind="message.delta", **payload):
    return AgentEvent(
        type=kind,
        sequence=sequence,
        request_id="synthetic",
        run_id=str(s.run),
        agent_version_id=str(s.rows[AgentRun]["agent_version_id"]),
        timestamp=datetime.now(UTC),
        payload=payload,
    )


@pytest.mark.parametrize("change", ["subject", "sibling", "revoke", "role", "actor", "receipt"])
async def test_queued_frame_rechecks_committed_rows(site, change):
    request = _install(site)
    s = site.store
    changes = {
        "subject": (CoachBinding, {"subject_id": uuid4()}),
        "sibling": (CoachBinding, {"conversation_id": uuid4()}),
        "revoke": (CoachBinding, {"revoked_at": datetime.now(UTC)}),
        "role": (WorkspaceMembership, {"role": "VIEWER"}),
        "actor": (User, {"is_active": False}),
        "receipt": (CoachRequest, {"client_token": uuid4().hex}),
    }
    delivered = []

    async def stream():
        yield _frame(s, 1, delta="visible")
        model, values = changes[change]
        with s.engine.begin() as db:
            db.execute(s.tables[model].update().values(**values))
        yield _frame(s, 2, delta="withheld")
        pytest.fail("read past revoked frame")

    async def send(message):
        delivered.append(message.get("body"))

    response = CoachStreamResponse(
        request, s.keys["thread_id"], stream(), request.scope["agenthub.coach.check"]
    )
    await response.stream_response(send)
    assert len(delivered) == 3 and b"visible" in delivered[1] and delivered[-1] == b""
    assert not site.app.state.coach_subscriptions
    assert len(site.queries) == 3
    assert all("final_output" not in sql and "run_steps" not in sql for sql in site.queries)


async def test_remote_revoke_during_silence_releases_reader(site, monkeypatch):
    request = _install(site)
    s = site.store
    closed = asyncio.Event()
    monkeypatch.setattr(coach_revocation, "IDLE_CHECK_SECONDS", 0.01)

    async def silent():
        try:
            with s.engine.begin() as db:
                db.execute(s.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
            await asyncio.Event().wait()
            yield
        finally:
            closed.set()

    async def send(message):
        assert not message.get("body")

    response = CoachStreamResponse(
        request, s.keys["thread_id"], silent(), request.scope["agenthub.coach.check"]
    )
    async with asyncio.timeout(2):
        await response.stream_response(send)
    assert closed.is_set() and not site.app.state.coach_subscriptions


async def test_json_commit_after_headers_withholds_body(site):
    _install(site)
    assert (await site.client.get(site.path)).json()["final_output"] == "answer"

    async def observer(scope, receive, send):
        async def intercept(message):
            await send(message)
            if message["type"] == "http.response.start":
                with site.store.engine.begin() as db:
                    db.execute(
                        site.store.tables[WorkspaceMembership].update().values(role="VIEWER")
                    )

        await site.app(scope, receive, intercept)

    async with AsyncClient(transport=ASGITransport(app=observer), base_url="http://test") as client:
        response = await client.get(site.path)
    assert response.status_code == 200 and not response.content
    assert response.headers["cache-control"] == "no-store"
    assert "content-length" not in response.headers
    assert (await site.client.get(site.path)).status_code == 404


@pytest.mark.parametrize("point", ["headers", "frame"])
async def test_revoke_in_inner_middleware_queue(site, point):
    _install(site)
    s = site.store
    owner = s.rows[CoachBinding]
    dispatched = []

    async def events():
        dispatched.append(True)
        yield _frame(s, 1, delta="withheld")

    async def inner(scope, receive, send):
        scope["app"] = site.app
        request = Request(scope)
        pin_delivery(request, site.access, owner["conversation_id"], owner["thread_id"])

        async def queued(message):
            if (point == "headers" and message["type"] == "http.response.start") or (
                point == "frame" and message.get("body")
            ):
                with s.engine.begin() as db:
                    db.execute(s.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
            await send(message)

        response = CoachStreamResponse(
            request,
            owner["thread_id"],
            events(),
            scope["agenthub.coach.check"],
            headers={"X-AgentHub-Run-Id": str(s.run)},
        )
        await response(scope, receive, queued)

    async with AsyncClient(
        transport=ASGITransport(app=CoachBoundary(inner)), base_url="http://test"
    ) as client:
        response = await client.get(site.path + "/stream")
    assert "withheld" not in response.text
    if point == "headers":
        assert not dispatched and response.status_code == 404
        assert "x-agenthub-run-id" not in response.headers
    else:
        assert dispatched and response.status_code == 200 and not response.content
    assert not site.app.state.coach_subscriptions


async def test_reused_unclaimed_run_never_owns_dispatch_or_cleanup(case):
    case.run.status = "RUNNING"
    case.run.execution_owner = None
    case.service.ensure_stream_run.return_value = PreparedTurnRun(
        turn=case.turn, run_id=case.run.id, run=case.run, reused=True
    )

    async def replay(*args, **kwargs):
        assert kwargs["run_id"] == case.run.id
        if False:
            yield

    async def send(message):
        assert not message.get("body")

    case.runtime.attach_stream.side_effect = replay
    response = await submit_coach_turn(*case.args, material_text="not for redispatch")
    await response.stream_response(send)
    case.runtime.attach_stream.assert_called_once()
    case.runtime.open_stream.assert_not_called()
    case.runtime.stream.assert_not_called()
    case.runtime.close_unstarted_stream.assert_not_called()


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "NEEDS_ATTENTION", "CANCELLED"])
async def test_terminal_replay_drops_provisional_and_contradictory_events(store, status):
    run = SimpleNamespace(**(store.rows[AgentRun] | {"status": status, "final_output": "answer"}))

    async def events():
        yield _frame(store, 1, delta="provisional")
        yield _frame(store, 2, "run.completed", status="SUCCEEDED", output="answer")
        yield _frame(store, 3, delta="late")

    frames = [frame.type async for frame in coach_events(events(), run)]
    assert frames == (["run.completed"] if status == "SUCCEEDED" else [])
