"""FINAL-20: experiment created through the real HTTP API, executed by the formal Runner."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationMetricResult
from packages.evaluation.runner import AgentRuntimeEvaluationDriver, ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService, get_template
from packages.evaluation.service import EvaluationDatasetService
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7b_experiments import _item, _manager_context, _pricing

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_RESPONSE = ModelResponse(
    content="answer-dev-1",
    provider="fake",
    model="frozen-model-a",
    usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0),
)


async def test_http_api_creates_v2_experiment_and_worker_executes(db_factory) -> None:
    settings = Settings(testing=True, run_execution_in_worker=False)
    async with db_factory() as session:
        base = await _seed(session, label=f"http-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        dataset = await EvaluationDatasetService().create_dataset(
            session, context=_manager_context(base), name=f"http-{uuid4().hex}"
        )
        version = await EvaluationDatasetService().create_version(
            session,
            context=_manager_context(base),
            dataset_id=dataset.id,
            items=[_item("dev-1", split="DEV", ordinal=0, category="KNOWLEDGE_QA")],
        )
        await EvaluationDatasetService().publish_version(
            session,
            context=_manager_context(base),
            dataset_id=dataset.id,
            version_id=version.id,
        )
        pricing = await _pricing(session, base)
        from packages.evaluation.policy.service import EvaluationPolicyService

        policy_service = EvaluationPolicyService(session)
        policy_version = await policy_service.create_draft(
            workspace_id=ws, created_by=user, name=f"p-{uuid4().hex}", mode="READ_ONLY"
        )
        await policy_service.publish(workspace_id=ws, version_id=policy_version.id)
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=ws, created_by=user, name=f"prof-{uuid4().hex}",
            config=get_template("FACT_QA"),
        )
        await profile_service.publish(workspace_id=ws, version_id=profile.id)
        await session.commit()

    app = create_app(settings)
    app.state.db_session_factory = db_factory
    app.state.agent_run_service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: ScriptedGateway([_RESPONSE] * 4),
    )
    prefix = f"/api/v1/workspaces/{ws}/evaluation"
    async with _client(app, user, settings) as client:
        created = await client.post(
            f"{prefix}/experiments",
            json={
                "name": f"http-exp-{uuid4().hex}",
                "description": None,
                "dataset_version_id": str(version.id),
                "split": "DEV",
                "purpose": "DEVELOPMENT",
                "repetitions": 1,
                "evidence_level": "DETERMINISTIC_CONFORMANCE",
                "execution_policy_version_id": str(policy_version.id),
                "profile_version_id": str(profile.id),
                "budget_policy": {},
            },
        )
        assert created.status_code in {200, 201}, created.text
        experiment = created.json()
        assert experiment["execution_policy_version_id"] == str(policy_version.id)
        assert experiment["profile_version_id"] == str(profile.id)
        experiment_id = experiment["id"]
        added = await client.post(
            f"{prefix}/experiments/{experiment_id}/variants",
            json={
                "label": "v1",
                "agent_version_id": str(base["version"].id),
                "pricing_snapshot_id": str(pricing.id),
                "ordinal": 0,
                "variant_metadata": {},
            },
        )
        assert added.status_code in {200, 201}, added.text
        finalized = await client.post(f"{prefix}/experiments/{experiment_id}/finalize")
        assert finalized.status_code == 200, finalized.text
        started = await client.post(f"{prefix}/experiments/{experiment_id}/runs", json={})
        assert started.status_code in {200, 201}, started.text
        run_id = started.json()["id"]

    async def context_factory(_run):
        return _manager_context(base)

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory, model_gateway_factory=lambda _s: ScriptedGateway([_RESPONSE] * 4)
        ),
        context_factory,
    )
    from uuid import UUID

    await ExperimentRunner(db_factory, driver=driver).execute(
        run_id=UUID(run_id), owner="http20", settings=settings
    )
    async with db_factory() as session:
        metrics = EvaluationMetricsService()
        context = _manager_context(base)
        snapshot = await metrics.materialize_metrics(
            session, context=context, run_id=UUID(run_id)
        )
        rows = list(
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.workspace_id == ws,
                    EvaluationMetricResult.experiment_run_id == UUID(run_id),
                    EvaluationMetricResult.dimension == "PROFILE",
                )
            )
        )
    assert snapshot is not None
    by_name = {row.metric_name: row for row in rows}
    assert by_name["profile_task_success_rate"].value == 1.0
    assert by_name["profile_pass_rate"].value == 1.0
