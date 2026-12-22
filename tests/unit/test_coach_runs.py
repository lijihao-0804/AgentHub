from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.routes import coach_runs
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.sse import event_to_sse
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import WorkspaceExecutionContext


@pytest.fixture
def api(monkeypatch):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(coach_runs.router)
    app.state.settings = SimpleNamespace(sse_heartbeat_seconds=10)
    app.state.db_session_factory = object()
    context = WorkspaceExecutionContext(
        organization={
            "organization_id": str(uuid4()),
            "org_role": "member",
            "principal": {"request_id": "req", "trace_id": "trace", "user_id": str(uuid4())},
        },
        workspace_id=str(uuid4()),
        permissions={"agent_run"},
    )
    access = CoachAccess(context, uuid4(), uuid4())
    app.dependency_overrides[coach_access] = lambda: access
    conversation = uuid4()
    run = AgentRun(
        id=uuid4(),
        agent_version_id=uuid4(),
        thread_id=uuid4(),
        status="RUNNING",
        input_text="private",
        final_output="answer",
        total_tokens=12,
        total_input_tokens=8,
        total_output_tokens=4,
        model_step_count=2,
        tool_call_count=1,
        created_by=uuid4(),
    )
    calls = Mock()
    calls.binding = AsyncMock(return_value=run.thread_id)
    calls.scope = AsyncMock(return_value=run)
    calls.runtime.return_value.cancel = AsyncMock()
    monkeypatch.setattr(coach_runs.CoachBindings, "require", calls.binding)
    monkeypatch.setattr(coach_runs, "require_coach_run", calls.scope)
    monkeypatch.setattr(coach_runs, "get_coach_runtime", calls.runtime)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            calls=calls,
            access=access,
            conversation=conversation,
            run=run,
            path=f"/api/v1/coach/conversations/{conversation}/runs/{run.id}",
        )


def _expected(run):
    return {
        "id": str(run.id),
        "status": run.status,
        "thread_id": str(run.thread_id),
        "agent_version_id": str(run.agent_version_id),
        "total_tokens": 12,
        "total_input_tokens": 8,
        "total_output_tokens": 4,
        "model_step_count": 2,
        "tool_call_count": 1,
        "final_output": "answer" if run.status == "SUCCEEDED" else None,
        "failure_code": run.failure_code,
    }


@pytest.mark.parametrize("status", ["RUNNING", "FAILED", "SUCCEEDED", "NEEDS_ATTENTION"])
def test_status_allowlist_and_scope(api, status):
    api.run.status = status
    api.run.failure_code = "UNAVAILABLE" if status == "FAILED" else None
    response = api.client.get(api.path)
    assert response.status_code == 200
    assert response.json() == _expected(api.run)
    assert api.calls.mock_calls == [
        call.binding(
            api.access.context,
            subject_id=api.access.subject_id,
            agent_id=api.access.agent_id,
            conversation_id=api.conversation,
        ),
        call.scope(
            api.client.app.state.db_session_factory,
            api.access.context,
            thread_id=api.run.thread_id,
            agent_id=api.access.agent_id,
            run_id=api.run.id,
            status_only=True,
        ),
    ]


@pytest.mark.parametrize("method,suffix", [("GET", ""), ("GET", "/stream"), ("POST", "/cancel")])
@pytest.mark.parametrize("denied", ["binding", "scope"])
def test_denied_before_runtime(api, method, suffix, denied):
    getattr(api.calls, denied).side_effect = AgentHubError("NOT_FOUND", "Missing.", 404)
    response = api.client.request(method, api.path + suffix)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert [c[0] for c in api.calls.mock_calls] == (
        ["binding"] if denied == "binding" else ["binding", "scope"]
    )


def test_cancel_rechecks_and_projects_latest_status(api):
    latest = AgentRun(**{k: v for k, v in vars(api.run).items() if not k.startswith("_")})
    latest.status = "CANCELLED"
    api.calls.scope.side_effect = [api.run, latest]
    response = api.client.post(api.path + "/cancel")
    assert response.status_code == 200
    assert response.json() == _expected(latest)
    api.calls.runtime.return_value.cancel.assert_awaited_once_with(
        api.access.context, run_id=api.run.id
    )
    assert [c[0] for c in api.calls.mock_calls] == [
        "binding",
        "scope",
        "runtime",
        "runtime().cancel",
        "binding",
        "scope",
    ]


@pytest.mark.parametrize("query,cursor", [("", 0), ("?after_sequence=8", 8)])
def test_native_stream(api, query, cursor):
    event = AgentEvent(
        sequence=cursor + 1,
        type="message.delta",
        request_id="req",
        run_id=str(api.run.id),
        agent_version_id=str(api.run.agent_version_id),
        timestamp=datetime.now(UTC),
        payload={"delta": "提示"},
    )

    async def events():
        yield event

    attach = api.calls.runtime.return_value.attach_stream
    attach.return_value = events()
    response = api.client.get(api.path + "/stream" + query)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text == event_to_sse(event)
    attach.assert_called_once_with(
        api.access.context, run_id=api.run.id, after_sequence=cursor, prepared_run=api.run
    )


def test_negative_cursor_rejected(api):
    assert api.client.get(api.path + "/stream?after_sequence=-1").status_code == 422
    api.calls.runtime.assert_not_called()
