"""Unit tests for IC-13 ENVIRONMENT evidence collector and V2.0.2 HTTP API routes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.routes import evaluation as eval_routes
from packages.evaluation.evidence import collector


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_origin"),
    [
        ("READ_ONLY", "READ_ONLY_SNAPSHOT"),
        ("SANDBOX", "ISOLATED_REAL"),
        ("MOCK", "SIMULATED"),
        ("REPLAY", "SIMULATED"),
        ("LIVE", "LIVE"),
    ],
)
async def test_record_environment_fact_maps_policy_mode(
    monkeypatch: pytest.MonkeyPatch, mode: str, expected_origin: str
) -> None:
    workspace_id = uuid4()
    agent_run_id = uuid4()
    exp_run_id = uuid4()
    case_result_id = uuid4()
    policy_version_id = uuid4()
    binding = SimpleNamespace(
        workspace_id=workspace_id,
        experiment_run_id=exp_run_id,
        case_result_id=case_result_id,
        agent_run_id=agent_run_id,
        policy_version_id=policy_version_id,
        environment_instance_id=None,
    )
    version = SimpleNamespace(id=policy_version_id, mode=mode, environment_profile_ref="env-ref-1")
    recorded: list[dict] = []

    async def fake_load_binding(session, *, workspace_id, agent_run_id):
        return binding

    class FakeEvidenceService:
        def __init__(self, session) -> None:
            pass

        async def record_fact(self, **kwargs):
            recorded.append(kwargs)
            return SimpleNamespace(**kwargs)

    session = AsyncMock()
    session.scalar = AsyncMock(return_value=version)
    monkeypatch.setattr(collector, "load_binding", fake_load_binding)
    monkeypatch.setattr(collector, "EvidenceService", FakeEvidenceService)

    ok = await collector.record_environment_fact(
        session, workspace_id=workspace_id, agent_run_id=agent_run_id
    )
    assert ok is True
    assert len(recorded) == 1
    assert recorded[0]["kind"] == "ENVIRONMENT"
    assert recorded[0]["payload_safe_json"]["environment_origin"] == expected_origin
    assert recorded[0]["payload_safe_json"]["policy_mode"] == mode
    assert recorded[0]["payload_safe_json"]["environment_profile_ref"] == "env-ref-1"
    assert recorded[0]["dedup_key"] == f"ENVIRONMENT:{agent_run_id}"


@pytest.mark.asyncio
async def test_record_environment_fact_returns_false_without_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load_binding(session, *, workspace_id, agent_run_id):
        return None

    monkeypatch.setattr(collector, "load_binding", fake_load_binding)
    ok = await collector.record_environment_fact(
        AsyncMock(), workspace_id=uuid4(), agent_run_id=uuid4()
    )
    assert ok is False


def test_v202_evaluation_routes_and_policy_schema_registered() -> None:
    route_keys = {
        (method, route.path)
        for route in (*eval_routes.router.routes, *eval_routes.v2_router.routes)
        for method in getattr(route, "methods", set())
    }
    expected_routes = {
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/evaluation/experiment-runs/{run_id}/scoring-runs",
        ),
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/evaluation/scoring-runs/{scoring_run_id}/execute",
        ),
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/evaluation/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates/regate",
        ),
        ("POST", "/api/v1/workspaces/{workspace_id}/evaluation/online-policies"),
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/evaluation/online-policies/{policy_id}/publish",
        ),
        ("POST", "/api/v1/workspaces/{workspace_id}/evaluation/environment-profiles"),
        (
            "POST",
            "/api/v1/workspaces/{workspace_id}/evaluation/environment-profiles/{profile_id}/publish",
        ),
    }
    for key in expected_routes:
        assert key in route_keys, f"Missing route: {key}"

    req = eval_routes.EvaluationPolicyVersionCreateRequest(
        name="sandbox-policy",
        mode="SANDBOX",
        allowed_connection_ids=["conn-1"],
        effect_allowlist=["READ", "WRITE"],
        network_policy_ref="net-1",
        environment_profile_ref="env-1",
    )
    assert req.allowed_connection_ids == ["conn-1"]
    assert req.effect_allowlist == ["READ", "WRITE"]
    assert req.network_policy_ref == "net-1"
    assert req.environment_profile_ref == "env-1"


@pytest.mark.asyncio
async def test_read_only_role_can_list_v2_evaluation_resources() -> None:
    read_ctx = SimpleNamespace(
        workspace_id=str(uuid4()),
        user_id=str(uuid4()),
        permissions=frozenset({"evaluation_read"}),
    )
    session = AsyncMock()
    session.scalars = AsyncMock(return_value=[])
    assert (
        await eval_routes.list_execution_policies(uuid4(), context=read_ctx, session=session) == []
    )
    assert await eval_routes.list_profiles(uuid4(), context=read_ctx, session=session) == []
    assert await eval_routes.list_calibration_runs(uuid4(), context=read_ctx, session=session) == []
    assert await eval_routes.list_online_policies(uuid4(), context=read_ctx, session=session) == []
    assert (
        await eval_routes.list_environment_profiles(uuid4(), context=read_ctx, session=session)
        == []
    )
    assert (
        await eval_routes.list_scoring_runs(uuid4(), uuid4(), context=read_ctx, session=session)
        == []
    )
    templates = await eval_routes.list_profile_templates(uuid4(), context=read_ctx)
    assert "templates" in templates
