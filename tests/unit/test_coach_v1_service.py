"""Coach service boundary with real ASGI routing and no external services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from apps.agent_run_composition import QuotaRunService
from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.coach_runtime import get_coach_runtime
from apps.api.coach_version import require_coach_version
from apps.api.routes import coach, coach_runs
from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.publish import _resolved_spec
from packages.agent_runtime.runtime import AgentRunService
from packages.control_plane.rbac import ORGANIZATION_ADMIN_PERMISSIONS
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.http.quota import QuotaError
from packages.core.http.request_id import RequestIdMiddleware
from packages.model_gateway.quota import WorkspaceQuotas
from tests.unit.test_agent_publish import _agent, _profile


@pytest.fixture
def site(monkeypatch):
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    install_error_handlers(app)
    app.include_router(coach.router)
    app.include_router(coach_runs.router)
    app.state.settings = SimpleNamespace(
        sse_heartbeat_seconds=10, run_execution_in_worker=False, workspace_quotas=None
    )
    app.state.db_session_factory = MagicMock()
    context = WorkspaceExecutionContext(
        organization={
            "organization_id": str(uuid4()),
            "org_role": "OWNER",
            "principal": {"user_id": str(uuid4()), "request_id": "req", "trace_id": "trace"},
        },
        workspace_id=str(uuid4()),
        permissions=ORGANIZATION_ADMIN_PERMISSIONS,
    )
    access = CoachAccess(context, uuid4(), uuid4())
    app.dependency_overrides[coach_access] = lambda: access
    binding = AsyncMock(return_value=uuid4())
    reserve = AsyncMock()
    monkeypatch.setattr(coach.CoachBindings, "require", binding)
    monkeypatch.setattr(coach, "reserve_request", reserve)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            access=access,
            binding=binding,
            reserve=reserve,
            path=f"/api/v1/coach/conversations/{uuid4()}",
            body={"input_text": "A question", "client_token": uuid4().hex},
        )


def test_service_permissions_are_narrowed_without_changing_membership(site, monkeypatch):
    submit = AsyncMock(side_effect=AgentHubError("THREAD_NOT_FOUND", "Missing.", 404))
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    response = site.client.post(site.path + "/turns/stream", json=site.body)
    assert response.status_code == 404
    scoped = submit.await_args.kwargs["access"]
    assert scoped.context.permissions == {"agent_run", "workspace_read"}
    assert scoped.context == site.reserve.await_args.args[1] == site.binding.await_args.args[0]
    assert scoped.context.organization == site.access.context.organization
    assert scoped.subject_id == site.access.subject_id
    assert site.access.context.permissions == ORGANIZATION_ADMIN_PERMISSIONS


def test_pre_stream_error_does_not_publish_internal_details(site, monkeypatch):
    error = AgentHubError("PRIVATE_BACKEND", "private material", 503, headers={"X-Raw": "secret"})
    monkeypatch.setattr(coach, "submit_coach_turn", AsyncMock(side_effect=error))
    response = site.client.post(site.path + "/turns/stream", json=site.body)
    assert response.status_code == 503
    assert response.json()["error"] == {
        "code": "COACH_UNAVAILABLE",
        "message": "Coach is unavailable.",
        "request_id": response.headers["X-Request-ID"],
    }
    assert "x-raw" not in response.headers


@pytest.mark.parametrize(
    "update", [{"execution_origin": "EVALUATION"}, {"permissions": frozenset()}]
)
def test_invalid_execution_context_stops_before_reservation(site, update):
    access = site.access
    site.client.app.dependency_overrides[coach_access] = lambda: CoachAccess(
        access.context.model_copy(update=update), access.subject_id, access.agent_id
    )
    response = site.client.post(site.path + "/turns/stream", json=site.body)
    assert response.status_code == 403
    site.binding.assert_not_awaited()
    site.reserve.assert_not_awaited()


@pytest.mark.parametrize("cursor", ["1&after_sequence=0", "0&after_sequence=1"])
def test_bad_replay_cursor_fails_before_sse_headers(site, cursor):
    site.binding.side_effect = AgentHubError("THREAD_NOT_FOUND", "Missing.", 404)
    response = site.client.get(site.path + f"/runs/{uuid4()}/stream?after_sequence={cursor}")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    site.binding.assert_not_awaited()


def test_replay_upper_bound_keeps_scope_and_cursor(site, monkeypatch):
    run_id = uuid4()
    run = SimpleNamespace(
        id=run_id,
        thread_id=site.binding.return_value,
        thread_turn_id=uuid4(),
        agent_version_id=uuid4(),
    )
    scoped = AsyncMock(return_value=run)
    monkeypatch.setattr(coach_runs, "require_coach_run", scoped)
    runtime = MagicMock()
    monkeypatch.setattr(coach_runs, "get_coach_runtime", lambda _: runtime)

    async def replay(events):
        for event in events:
            yield event

    runtime.attach_stream.return_value = replay([])
    response = site.client.get(site.path + f"/runs/{run_id}/stream?after_sequence=2147483647")
    assert response.status_code == 200 and not response.content
    context = scoped.await_args.args[1]
    assert context.permissions == {"agent_run", "workspace_read"}
    runtime.attach_stream.assert_called_once_with(
        context, run_id=run_id, after_sequence=2147483647, prepared_run=run
    )


@pytest.mark.parametrize("change", ["gateway", "quota"])
def test_cached_quota_cannot_be_detached(site, change):
    app = site.client.app
    state = app.state
    request = Request({"type": "http", "app": app})
    quota = state.workspace_model_quota = MagicMock(spec=WorkspaceQuotas)
    service = state.coach_run_service = QuotaRunService(state.db_session_factory, quotas=quota)
    assert get_coach_runtime(request) is service
    if change == "gateway":
        service.model_gateway_factory = service.model_gateway_factory.factory
    else:
        state.workspace_model_quota = None
    with pytest.raises(QuotaError):
        get_coach_runtime(request)


@pytest.mark.parametrize(
    "change", ["factory", "memory_selector", "memory_writer", "terminal_observer", "ordinary"]
)
def test_cached_service_must_remain_isolated(site, change):
    app = site.client.app
    state = app.state
    request = Request({"type": "http", "app": app})
    service = state.coach_run_service = AgentRunService(state.db_session_factory)
    assert get_coach_runtime(request) is service
    if change == "factory":
        state.db_session_factory = MagicMock()
    elif change == "ordinary":
        state.agent_run_service = service
    else:
        setattr(service, change, object())
    with pytest.raises(AgentHubError) as caught:
        get_coach_runtime(request)
    assert caught.value.status_code == 503


@pytest.mark.asyncio
async def test_pinned_valid_fallback_plan_not_allowed_for_coach(monkeypatch):
    agent = _agent(model_retry_policy={"max_attempts": 1})
    profiles = tuple(
        _profile(profile_id=pid, workspace_id=agent.workspace_id)
        for pid in (agent.model_profile_id, uuid4())
    )
    spec = _resolved_spec(agent=agent, model=(profiles, {p.id: "fake" for p in profiles}), tools=())
    version = AgentVersion(
        id=uuid4(),
        workspace_id=agent.workspace_id,
        agent_id=agent.id,
        spec_schema_version=spec["spec_schema_version"],
        resolved_spec=spec,
        resolved_spec_hash=canonical_json_hash(spec),
    )
    assert len(verified_agent_spec(version).model_plan.fallbacks) == 1
    monkeypatch.setenv("AGENTHUB_COACH_VERSION_ID", str(version.id))
    monkeypatch.setenv("AGENTHUB_COACH_SPEC_HASH", version.resolved_spec_hash)
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalar = AsyncMock(return_value=version)
    access = CoachAccess(SimpleNamespace(workspace_id=str(agent.workspace_id)), uuid4(), agent.id)
    with pytest.raises(AgentHubError) as caught:
        await require_coach_version(factory, access, version.id)
    assert caught.value.code == "COACH_VERSION_UNAVAILABLE"
