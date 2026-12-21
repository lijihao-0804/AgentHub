"""HTTP disconnect before first iteration, with the actual Run and Turn storage."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from starlette.requests import ClientDisconnect

from apps.api.knowledge_dependencies import (
    admit_workspace_run,
    get_agent_run_queue,
    get_agent_run_workspace_context,
)
from apps.api.routes import agent_runs, threads
from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.agent_runtime.runtime import AgentRunService
from packages.core.http.admission import InProcessAdmissionController
from packages.evaluation.thread_adapter import ThreadProtection
from packages.threads.service import ThreadService
from tests.integration.test_m4d_streaming_budget import (
    TEST_DATABASE_URL,
    ScriptedStreamGateway,
    _seed,
    db_factory,  # noqa: F401
    migrated_database,  # noqa: F401
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.mark.parametrize("threaded", [False, True])
@pytest.mark.parametrize("worker", [False, True])
async def test_response_start_disconnect_preserves_dispatch_ownership(
    db_factory,  # noqa: F811
    monkeypatch,
    threaded,
    worker,
):
    base = await _seed(db_factory)
    context, version = base["context"], base["version"]
    gateway = ScriptedStreamGateway([])
    context = context.model_copy(update={"permissions": context.permissions | {"workspace_read"}})
    service = AgentRunService(
        db_factory, model_gateway_factory=lambda session: gateway, **run_policies()
    )
    app = FastAPI()
    for entry in (agent_runs, threads):
        app.include_router(entry.router)
        monkeypatch.setattr(entry, "get_production_agent_run_service", lambda request: service)
    queue = AsyncMock()
    app.dependency_overrides[get_agent_run_queue] = lambda: queue
    for dependency in (admit_workspace_run, get_agent_run_workspace_context):
        app.dependency_overrides[dependency] = lambda: context
    app.state.settings = SimpleNamespace(run_execution_in_worker=worker, sse_heartbeat_seconds=20)
    guard = InProcessAdmissionController(max_inflight=1, max_queue_depth=0)
    app.state.run_admission_controller = guard
    root = f"/api/v1/workspaces/{base['workspace_id']}"
    if threaded:
        thread = await ThreadService(
            db_factory, run_service=service, thread_protection=ThreadProtection()
        ).create_thread(context, agent_id=version.agent_id, title="Dropped before streaming")
        path = f"{root}/threads/{thread.id}/turns/stream"
    else:
        path = f"{root}/agent-versions/{version.id}/runs/stream"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "path": path,
        "method": "POST",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b'{"input_text":"hello"}'}

    async def send(message):
        sent.append((message["type"], message.get("status"), guard.snapshot().inflight))
        raise OSError("synthetic lost connection")

    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=6)
    except (OSError, ClientDisconnect):
        pass
    assert sent == [("http.response.start", 200, 1)]
    assert guard.snapshot().inflight == 0
    (await guard.acquire()).release()
    assert not gateway.requests
    async with db_factory() as session:
        run = (
            await session.scalars(select(AgentRun).where(AgentRun.agent_version_id == version.id))
        ).one()
        assert run.execution_owner is None
        assert (run.thread_id is not None) == threaded
        if worker:
            queue.enqueue.assert_awaited_once()
            assert queue.enqueue.await_args.kwargs["run_id"] == run.id
            assert run.status == "RUNNING"
        else:
            queue.enqueue.assert_not_awaited()
            assert run.status in ("FAILED", "CANCELLED")
            assert run.completed_at is not None and run.event_log_complete
            events = list(
                await session.scalars(
                    select(AgentRunEvent.event_type).where(AgentRunEvent.agent_run_id == run.id)
                )
            )
            assert len([e for e in events if e in {"run.cancelled", "run.failed"}]) == 1
            async with asyncio.timeout(3):
                replayed = [
                    e.type.value async for e in service.attach_stream(context, run_id=run.id)
                ]
            assert replayed == events
