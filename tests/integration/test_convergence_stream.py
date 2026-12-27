"""Mix the real producer paths and revoke the caller while an event is queued."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from starlette.requests import Request

from apps.api.app import create_app
from apps.api.knowledge_dependencies import get_agent_run_workspace_context
from apps.api.run_stream_response import RunStreamResponse
from apps.run_policies import run_policies
from packages.agent_runtime.events import AgentEvent, AgentEventType
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_service import AgentRunService
from packages.control_plane.models import WorkspaceMembership
from packages.control_plane.services import TenantService
from packages.core.config.settings import Settings
from packages.evaluation.thread_adapter import ThreadProtection
from packages.model_gateway.contracts import ModelResponse
from packages.threads.models import ThreadTurn
from packages.threads.service import ThreadService
from tests.integration.test_handoff_lifecycle import member
from tests.integration.test_hidden_turn_identity import _thread
from tests.integration.test_m4c_agent_runtime import ScriptedGateway
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.team8_auth import session_token

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("AGENTHUB_TEST_DATABASE_URL"), reason="disposable PostgreSQL required"
    ),
]


async def test_same_key_stream_and_sync_resolve_to_one_execution(db_factory):
    base, thread = await _thread(db_factory)
    async with db_factory() as session:
        ctx = (
            await TenantService().get_workspace_access(
                session,
                principal=base["context"].organization.principal,
                workspace_id=base["workspace_id"],
            )
        ).context
    gateway = ScriptedGateway(
        [ModelResponse(content="done", provider="fake", model="frozen-model-a")]
    )
    runs = AgentRunService(
        db_factory, model_gateway_factory=lambda session: gateway, **run_policies()
    )
    service = ThreadService(db_factory, run_service=runs, thread_protection=ThreadProtection())
    inputs = {"user_input": "synthetic request", "client_token": uuid4().hex}

    async def stream_entry():
        turn = await service.open_turn(
            ctx, thread.id, **inputs, agent_version_id=base["version"].id
        )
        prepared = await service.ensure_stream_run(
            ctx, thread_id=thread.id, turn=turn, agent_version_id=base["version"].id
        )
        if prepared.run:
            await runs.execute_prepared_run(ctx, run_id=prepared.run_id)
        return prepared

    submitted, prepared = await asyncio.gather(
        service.submit_turn(ctx, thread.id, **inputs), stream_entry()
    )
    replay = await stream_entry()
    assert submitted.run_id == prepared.run_id == replay.run_id
    assert replay.reused and replay.run is None
    assert len(gateway.requests) == 1
    async with db_factory() as session:
        for kind in (AgentRun, ThreadTurn):
            assert (
                await session.scalar(
                    select(func.count()).select_from(kind).where(kind.thread_id == thread.id)
                )
                == 1
            )
        stored = await session.get(AgentRun, replay.run_id)
        assert stored.status == "SUCCEEDED" and stored.final_output == "done"


async def test_stream_filters_frame_buffered_before_membership_downgrade(db_factory):
    base, _ = await _thread(db_factory)
    actor, _ = await member(db_factory, base, role="DEVELOPER")
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    token = await session_token(db_factory, actor.id, settings)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "app": app,
            "headers": [(b"authorization", ("Bearer " + token).encode())],
        }
    )
    request.state.request_id = uuid4().hex
    workspace = base["workspace_id"]
    ctx = await get_agent_run_workspace_context(workspace, request)
    assert "agent_run" in ctx.permissions
    marker = uuid4().hex

    def frame(number, text):
        return AgentEvent(
            sequence=number,
            type=AgentEventType.MESSAGE_DELTA,
            request_id=request.state.request_id,
            run_id=str(base["version"].id),
            agent_version_id=str(base["version"].id),
            timestamp=datetime.now(UTC),
            payload={"delta": text},
        )

    late = frame(2, marker)
    closed = []

    async def stream():
        try:
            yield frame(1, "allowed")
            async with db_factory() as session:
                membership = await session.get(WorkspaceMembership, (workspace, actor.id))
                membership.role = "VIEWER"
                await session.commit()
            yield late
        finally:
            closed.append(True)

    response = RunStreamResponse(stream(), request)
    output = "".join([part async for part in response.body_iterator])
    assert "allowed" in output and marker not in output and closed == [True]
    current = await get_agent_run_workspace_context(workspace, request)
    assert "agent_run" not in current.permissions
