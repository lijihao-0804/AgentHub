"""FINAL-20: experiment created through the real HTTP API, executed by the formal Runner."""

from __future__ import annotations

from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from celery import Celery
from sqlalchemy import select

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationMetricResult
from packages.evaluation.queue import CeleryExperimentRunQueue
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


class _ExperimentQueue(CeleryExperimentRunQueue):
    """Keep production message construction and intercept only broker delivery."""

    def __init__(self) -> None:
        super().__init__(Mock(spec_set=Celery))

    def take(self, response_id: str) -> UUID:
        run_id = UUID(response_id)
        self.celery_app.send_task.assert_called_once_with(
            "agenthub.execute_experiment_run", args=[str(run_id)], ignore_result=True
        )
        return run_id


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
            workspace_id=ws,
            created_by=user,
            name=f"prof-{uuid4().hex}",
            config=get_template("FACT_QA"),
        )
        await profile_service.publish(workspace_id=ws, version_id=profile.id)
        await session.commit()

    app = create_app(settings)
    queue = app.state.experiment_run_queue = _ExperimentQueue()
    app.state.db_session_factory = db_factory
    app.state.agent_run_service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: ScriptedGateway([_RESPONSE] * 4),
        **run_policies(),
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
        defaulted = await client.post(
            f"{prefix}/experiments",
            json={
                "name": f"http-default-{uuid4().hex}",
                "description": None,
                "dataset_version_id": str(version.id),
                "split": "DEV",
                "purpose": "DEVELOPMENT",
                "repetitions": 1,
                "evidence_level": "DETERMINISTIC_CONFORMANCE",
            },
        )
        assert defaulted.status_code in {200, 201}, defaulted.text
        assert defaulted.json()["execution_policy_version_id"] is not None
        policies = await client.get(f"{prefix}/execution-policies")
        assert policies.status_code == 200, policies.text
        default_policy = next(
            item
            for item in policies.json()
            if item["id"] == defaulted.json()["execution_policy_version_id"]
        )
        assert default_policy["mode"] == "READ_ONLY"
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
        run_id = queue.take(started.json()["id"])

    async def context_factory(_run):
        return _manager_context(base)

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory,
            model_gateway_factory=lambda _s: ScriptedGateway([_RESPONSE] * 4),
            **run_policies(),
        ),
        context_factory,
    )
    await ExperimentRunner(db_factory, driver=driver).execute(
        run_id=run_id, owner="http20", settings=settings
    )
    async with db_factory() as session:
        metrics = EvaluationMetricsService()
        context = _manager_context(base)
        snapshot = await metrics.materialize_metrics(session, context=context, run_id=run_id)
        rows = list(
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.workspace_id == ws,
                    EvaluationMetricResult.experiment_run_id == run_id,
                    EvaluationMetricResult.dimension == "PROFILE",
                )
            )
        )
    assert snapshot is not None
    by_name = {row.metric_name: row for row in rows}
    assert by_name["profile_task_success_rate"].value == 1.0
    assert by_name["profile_pass_rate"].value == 1.0


async def test_http_api_tool_experiment_executes_tool_dispatch(db_factory) -> None:
    from packages.evaluation.evidence.models import EvaluationEvidenceRecord
    from tests.integration.test_eval_phase4_tool_ops_e2e import _CALL, _FINAL, _TOOL_SPEC

    settings = Settings(testing=True, run_execution_in_worker=False)
    async with db_factory() as session:
        base = await _seed(session, label=f"httptool-{uuid4().hex}", tool_spec=_TOOL_SPEC)
        ws, user = base["workspace_id"], base["user"].id
        context = _manager_context(base)
        dataset = await EvaluationDatasetService().create_dataset(
            session, context=context, name=f"httptool-{uuid4().hex}"
        )
        version = await EvaluationDatasetService().create_version(
            session,
            context=context,
            dataset_id=dataset.id,
            items=[_item("tool-1", split="DEV", ordinal=0, category="TOOL")],
        )
        await EvaluationDatasetService().publish_version(
            session, context=context, dataset_id=dataset.id, version_id=version.id
        )
        pricing = await _pricing(session, base)
        from packages.evaluation.policy.service import EvaluationPolicyService

        policy_service = EvaluationPolicyService(session)
        policy = await policy_service.create_draft(
            workspace_id=ws, created_by=user, name=f"tp-{uuid4().hex}", mode="READ_ONLY"
        )
        await policy_service.publish(workspace_id=ws, version_id=policy.id)
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=ws,
            created_by=user,
            name=f"tp-{uuid4().hex}",
            config={
                "scorers": [
                    {"id": "safe", "type": "SAFETY_ASSERTION", "role": "REQUIRED"},
                    {"id": "contract", "type": "TOOL_CONTRACT", "role": "DIAGNOSTIC"},
                ],
                "quality_weights": {},
            },
        )
        await profile_service.publish(workspace_id=ws, version_id=profile.id)
        await session.commit()

    app = create_app(settings)
    queue = app.state.experiment_run_queue = _ExperimentQueue()
    app.state.db_session_factory = db_factory
    app.state.agent_run_service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: ScriptedGateway([_CALL, _FINAL]),
        **run_policies(),
    )
    prefix = f"/api/v1/workspaces/{ws}/evaluation"
    async with _client(app, user, settings) as client:
        created = await client.post(
            f"{prefix}/experiments",
            json={
                "name": f"http-tool-{uuid4().hex}",
                "description": None,
                "dataset_version_id": str(version.id),
                "split": "DEV",
                "purpose": "DEVELOPMENT",
                "repetitions": 1,
                "evidence_level": "DETERMINISTIC_CONFORMANCE",
                "execution_policy_version_id": str(policy.id),
                "profile_version_id": str(profile.id),
                "budget_policy": {},
            },
        )
        assert created.status_code in {200, 201}, created.text
        experiment_id = created.json()["id"]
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
        await client.post(f"{prefix}/experiments/{experiment_id}/finalize")
        started = await client.post(f"{prefix}/experiments/{experiment_id}/runs", json={})
        assert started.status_code in {200, 201}, started.text
        run_id = queue.take(started.json()["id"])

    class _Gateway:
        def __init__(self):
            self.responses = [_CALL, _FINAL]
            self.requests = []

        async def generate_resolved(self, context, plan, request):
            del context
            self.requests.append(request)
            index = min(len(self.requests) - 1, len(self.responses) - 1)
            return self.responses[index]

    async def context_factory(_run):
        return _manager_context(base)

    await ExperimentRunner(
        db_factory,
        driver=AgentRuntimeEvaluationDriver(
            AgentRunService(
                db_factory, model_gateway_factory=lambda _s: _Gateway(), **run_policies()
            ),
            context_factory,
        ),
    ).execute(run_id=run_id, owner="http20t", settings=settings)
    async with db_factory() as session:
        dispatches = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == ws,
                    EvaluationEvidenceRecord.kind == "TOOL_DISPATCH",
                )
            )
        )
        from packages.evaluation.models import EvaluationExperimentRun
        from packages.evaluation.policy.models import EvaluationRunBinding

        run_row = await session.get(EvaluationExperimentRun, run_id)
        binding = await session.scalar(
            select(EvaluationRunBinding).where(EvaluationRunBinding.experiment_run_id == run_id)
        )
    assert dispatches and dispatches[0].payload_safe_json["decision"] == "ALLOW"
    assert binding is not None
    assert binding.lease_fence == run_row.lease_generation
    assert binding.case_result_id is not None


async def test_http_api_customer_experiment_runs_scenario_worker(db_factory) -> None:
    from packages.evaluation.evidence.models import EvaluationEvidenceRecord
    from packages.evaluation.scenario_driver import ScriptedScenarioDriver
    from packages.evaluation.scenario_runner import ScenarioEvaluationDriver
    from packages.tools.models import Customer
    from tests.integration.test_eval_phase4_customer_e2e import _ITEM as CUSTOMER_ITEM

    settings = Settings(testing=True, run_execution_in_worker=False)
    async with db_factory() as session:
        base = await _seed(session, label=f"httpcust-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        context = _manager_context(base)
        item = {**CUSTOMER_ITEM, "split": "DEV"}
        dataset = await EvaluationDatasetService().create_dataset(
            session, context=context, name=f"httpcust-{uuid4().hex}"
        )
        version = await EvaluationDatasetService().create_version(
            session, context=context, dataset_id=dataset.id, items=[item], schema_version=2
        )
        await EvaluationDatasetService().publish_version(
            session, context=context, dataset_id=dataset.id, version_id=version.id
        )
        pricing = await _pricing(session, base)
        from packages.evaluation.policy.service import EvaluationPolicyService

        policy_service = EvaluationPolicyService(session)
        policy = await policy_service.create_draft(
            workspace_id=ws, created_by=user, name=f"cp-{uuid4().hex}", mode="READ_ONLY"
        )
        await policy_service.publish(workspace_id=ws, version_id=policy.id)
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=ws,
            created_by=user,
            name=f"cp-{uuid4().hex}",
            config=get_template("CUSTOMER_SERVICE"),
        )
        await profile_service.publish(workspace_id=ws, version_id=profile.id)
        await session.commit()

    app = create_app(settings)
    queue = app.state.experiment_run_queue = _ExperimentQueue()
    app.state.db_session_factory = db_factory
    app.state.agent_run_service = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: ScriptedGateway([_RESPONSE] * 10),
        **run_policies(),
    )
    prefix = f"/api/v1/workspaces/{ws}/evaluation"
    async with _client(app, user, settings) as client:
        created = await client.post(
            f"{prefix}/experiments",
            json={
                "name": f"http-cust-{uuid4().hex}",
                "description": None,
                "dataset_version_id": str(version.id),
                "split": "DEV",
                "purpose": "DEVELOPMENT",
                "repetitions": 1,
                "evidence_level": "DETERMINISTIC_CONFORMANCE",
                "execution_policy_version_id": str(policy.id),
                "profile_version_id": str(profile.id),
                "budget_policy": {},
            },
        )
        assert created.status_code in {200, 201}, created.text
        experiment_id = created.json()["id"]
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
        await client.post(f"{prefix}/experiments/{experiment_id}/finalize")
        started = await client.post(f"{prefix}/experiments/{experiment_id}/runs", json={})
        assert started.status_code in {200, 201}, started.text
        run_id = queue.take(started.json()["id"])

    async def context_factory(_run):
        # Match the worker's execution origin while retaining the caller's permissions.
        return _manager_context(base).model_copy(update={"execution_origin": "EVALUATION"})

    async def fixture_factory(ctx):
        async with db_factory() as session:
            customer = Customer(
                workspace_id=ctx.workspace_id,
                customer_ref=f"cust-{uuid4().hex}",
                name="Customer",
            )
            session.add(customer)
            await session.commit()
            return customer.id

    runtime = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: ScriptedGateway([_RESPONSE] * 10),
        **run_policies(),
    )
    await ExperimentRunner(
        db_factory,
        driver=ScenarioEvaluationDriver(
            ScriptedScenarioDriver(runtime, driver_kind="controlled"),
            context_factory,
            fixture_factory,
        ),
    ).execute(run_id=run_id, owner="http20c", settings=settings)
    async with db_factory() as session:
        business = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == ws,
                    EvaluationEvidenceRecord.kind == "BUSINESS_ASSERTION",
                )
            )
        )
    assert business and business[0].payload_safe_json["success"] is True
    assert len(business) == 1
    assert business[0].experiment_run_id == run_id
    assert business[0].case_result_id is not None
    assert business[0].payload_safe_json["trial_key"] == str(business[0].case_result_id)
