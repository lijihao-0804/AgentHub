"""A real HTTP profile, frozen experiment and materialization against synthetic inputs."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from apps.api.app import create_app
from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationMetricResult,
)
from packages.evaluation.runner import AgentRuntimeEvaluationDriver, ExperimentRunner
from packages.evaluation.scoring.catalog import CaseShape
from packages.evaluation.scoring.preflight import _shapes
from packages.evaluation.service import EvaluationDatasetService
from packages.model_gateway.contracts import ModelResponse
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_eval_http_api_e2e_final20 import _RESPONSE, _ExperimentQueue
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _seed
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as _factory
from tests.integration.test_m5a_approval_runtime import migrated_database as _migrate
from tests.integration.test_m7b_experiments import (
    _item,
    _manager_context,
    _pricing,
    _published_version,
)

db_factory = _factory
migrated_database = _migrate
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_citation_preflight_rejects_unusable_references_without_projecting_gold(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=f"citation-{uuid4().hex}")
        for answer, handles, valid in (
            ("A", ["a", "b"], True),
            ("A", [], False),
            ("A", ["a", "a"], False),
            ("A", ["a", "b\u3000"], False),
            ("A", ["x" * 257], False),
            ("A", [f"k{i}" for i in range(257)], False),
            ("\t ", ["a"], False),
        ):
            item = _item("case", split="DEV", ordinal=0, category="KNOWLEDGE_QA")
            item["expected"] = {"answer": answer, "citations": handles}
            _, version = await _published_version(session, base, items=[item])
            shapes = await _shapes(session, base["workspace_id"], version.id, "DEV")
            assert shapes == {CaseShape("KNOWLEDGE_QA", cited=valid)}


async def test_catalog_to_real_experiment_and_evidence(db_factory):
    settings = Settings(testing=True, run_execution_in_worker=False)
    async with db_factory() as session:
        other = await _seed(session, label=f"alternate-{uuid4().hex}")
        base = await _seed(session, label=f"catalog-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        context = _manager_context(base)
        datasets = EvaluationDatasetService()
        dataset = await datasets.create_dataset(
            session, context=context, name=f"cases-{uuid4().hex}"
        )
        items = [
            _item("dev-1", split="DEV", ordinal=0, category="KNOWLEDGE_QA"),
            _item("never-show-this", split="HOLDOUT", ordinal=1, category="TOOL"),
        ]
        version = await datasets.create_version(
            session, context=context, dataset_id=dataset.id, items=items
        )
        await datasets.publish_version(
            session, context=context, dataset_id=dataset.id, version_id=version.id
        )
        pricing = await _pricing(session, base)
        await session.commit()
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    queue = app.state.experiment_run_queue = _ExperimentQueue()
    prefix = f"/api/v1/workspaces/{ws}/evaluation"
    body = {"dataset_version_id": str(version.id), "split": "DEV"}
    async with _client(app, user, settings) as client:
        resp = await client.get(f"{prefix}/profile-catalog")
        assert resp.status_code == 200, resp.text
        recipes = {item["key"]: item for item in resp.json()}
        recipe = recipes["RESEARCH_QA"]
        draft = {
            "name": "Evidence and answer",
            "key": recipe["key"],
            "revision": recipe["revision"],
        }
        url = f"{prefix}/profiles/from-template"
        assert (await client.post(url, json={**draft, "revision": "0" * 64})).status_code == 409
        assert (await client.post(url, json={**draft, "config": {}})).status_code == 422
        made = await client.post(url, json=draft)
        assert made.status_code == 201, made.text
        assert made.json()["status"] == "DRAFT"
        assert (await client.post(url, json=draft)).status_code == 409
        pid = made.json()["id"]
        body["profile_version_id"] = pid
        preview = f"{prefix}/profile-preflight"
        assert (await client.post(preview, json=body)).status_code == 409
        assert (await client.post(f"{prefix}/profiles/versions/{pid}/publish")).status_code == 200
        profiles = (await client.get(f"{prefix}/profiles")).json()
        assert any(p["name"] == draft["name"] and p["id"] == pid for p in profiles)
        held = await client.post(preview, json={**body, "split": "HOLDOUT"})
        assert held.json() == {
            "split": "HOLDOUT",
            "compatible": False,
            "mode": "profile",
            "categories": [],
            "recommended": [],
            "reasons": ["INCOMPATIBLE_SCORER"],
        }
        result = await client.post(preview, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["compatible"] and "RESEARCH_QA" in result.json()["recommended"]
        assert "dev-1" not in result.text
        invalid = await client.post(
            url,
            json={
                "key": "TOOL_CALL",
                "name": "Tools",
                "revision": recipes["TOOL_CALL"]["revision"],
            },
        )
        bad_id = invalid.json()["id"]
        await client.post(f"{prefix}/profiles/versions/{bad_id}/publish")
        args = {
            **body,
            "name": "trial",
            "purpose": "DEVELOPMENT",
            "repetitions": 1,
            "evidence_level": "DETERMINISTIC_CONFORMANCE",
            "budget_policy": {},
        }
        bad = await client.post(
            f"{prefix}/experiments", json={**args, "profile_version_id": bad_id}
        )
        assert bad.status_code == 422 and "EVALUATION_PROFILE_INCOMPATIBLE" in bad.text, bad.text
        # The split alone is compatible. The ordinary agent lacks the team's
        # built-in coordinator, so admission must stop before any model call.
        team = await client.post(
            url,
            json={
                "key": "RESEARCH_TEAM",
                "name": "Team",
                "revision": recipes["RESEARCH_TEAM"]["revision"],
            },
        )
        team_id = team.json()["id"]
        await client.post(f"{prefix}/profiles/versions/{team_id}/publish")
        study = await client.post(
            f"{prefix}/experiments", json={**args, "profile_version_id": team_id, "name": "team"}
        )
        assert study.status_code in {200, 201}, study.text
        not_capable = await client.post(
            f"{prefix}/experiments/{study.json()['id']}/variants",
            json={
                "label": "control",
                "agent_version_id": str(base["version"].id),
                "pricing_snapshot_id": str(pricing.id),
                "ordinal": 0,
                "variant_metadata": {},
            },
        )
        assert (
            not_capable.status_code == 422
            and "EVALUATION_AGENT_CAPABILITY_REQUIRED" in not_capable.text
        ), not_capable.text
        exp = await client.post(f"{prefix}/experiments", json=args)
        assert exp.status_code in {200, 201}, exp.text
        endpoint = f"{prefix}/experiments/{exp.json()['id']}"
        added = await client.post(
            f"{endpoint}/variants",
            json={
                "label": "control",
                "agent_version_id": str(base["version"].id),
                "pricing_snapshot_id": str(pricing.id),
                "ordinal": 0,
                "variant_metadata": {},
            },
        )
        assert added.status_code in {200, 201}, added.text
        assert (await client.post(f"{endpoint}/finalize")).status_code == 200
        started = await client.post(f"{endpoint}/runs", json={})
        run_id = queue.take(started.json()["id"])
    async with _client(app, other["user"].id, settings) as client:
        wrong = f"/api/v1/workspaces/{other['workspace_id']}/evaluation"
        assert (await client.post(f"{wrong}/profile-preflight", json=body)).status_code == 404
        assert pid not in (await client.get(f"{wrong}/profiles")).text
        assert (await client.post(f"{wrong}/profiles/versions/{pid}/publish")).status_code == 404

    async def context_factory(_run):
        return context

    model = ModelResponse(
        content='{"answer":"answer-dev-1","citation_ids":["chunk-dev-1"]}',
        provider="fake",
        model="frozen-model-a",
        usage=_RESPONSE.usage,
    )
    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory,
            model_gateway_factory=lambda _s: ScriptedGateway([model] * 4),
            **run_policies(),
        ),
        context_factory,
    )
    await ExperimentRunner(db_factory, driver=driver).execute(
        run_id=run_id, owner="catalog", settings=settings
    )
    async with db_factory() as session:
        await EvaluationMetricsService().materialize_metrics(
            session, context=context, run_id=run_id
        )
        result = await session.scalar(
            select(EvaluationMetricResult).where(
                EvaluationMetricResult.experiment_run_id == run_id,
                EvaluationMetricResult.metric_name == "profile_task_success_rate",
            )
        )
        assert result is not None and result.value == 1
        obs = await session.scalar(
            select(EvaluationExperimentCaseResult.observation).where(
                EvaluationExperimentCaseResult.experiment_run_id == run_id
            )
        )
        assert (
            obs["cited_answer_v1"]
            and "answer-dev-1" not in str(obs)
            and "chunk-dev-1" not in str(obs)
        )
        assert not await session.scalar(
            select(func.count())
            .select_from(EvaluationExperimentHoldoutExposure)
            .where(EvaluationExperimentHoldoutExposure.workspace_id == ws)
        )
