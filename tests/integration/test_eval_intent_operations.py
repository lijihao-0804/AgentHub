"""Run explicitly with pytest against an isolated AGENTHUB_TEST_DATABASE_URL."""

from uuid import uuid4

from sqlalchemy import func, select

from apps.api.app import create_app
from packages.core.config.settings import Settings
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentHoldoutExposure
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_eval_profile_catalog import db_factory, migrated_database, pytestmark
from tests.integration.test_m4c_agent_runtime import _seed
from tests.support.intent_operations import SUPPORTED, seed_ops, try_ops

__all__ = ["db_factory", "migrated_database", "pytestmark"]


async def test_unique_dev_handoff_and_preflight(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=uuid4().hex)
    workspace = base["workspace_id"]
    trusted = await seed_ops(db_factory, base)
    assert len(trusted) == 14 and set(trusted) == set(SUPPORTED)
    assert len({dataset for dataset, _ in trusted.values()}) == 13
    assert len({profile for _, profile in trusted.values()}) == 14

    settings = Settings(_env_file=None, testing=True, run_execution_in_worker=False)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    path = f"/api/v1/workspaces/{workspace}/evaluation"
    previews = []

    async def record(request):
        if request.url.path == path + "/profile-preflight":
            previews.append(request.method)

    async with _client(app, base["user"].id, settings) as client:
        client.event_hooks["request"].append(record)
        plans = {}
        for index, task in enumerate(SUPPORTED, 1):
            response = await client.post(path + "/intent-plan", json={"choice": task})
            assert response.status_code == 200, task
            plan = plans[task] = response.json()
            assert plan["task"] == task and plan["source"] == "choice" and plan["meter"] is None
            result = await try_ops(client, workspace, plan)
            assert result == {"status": "OK", "pair": trusted[task], "compatible": True}, task
            assert previews == ["POST"] * index

        plan = plans["FACT_QA"]
        matches = plan["matches"]
        rejected = [
            {**plan, "status": "EMPTY_RESPONSE"},
            {**plan, "task": "CLARIFY"},
            {**plan, "matches": None},
            {**plan, "recipe": plans["TOOL_CALL"]["recipe"]},
        ]
        for side in ("datasets", "profiles"):
            for patch in ({side: []}, {side: matches[side] * 2}, {side + "_more": True}):
                rejected.append({**plan, "matches": {**matches, **patch}})
        for candidate in rejected:
            result = await try_ops(client, workspace, candidate)
            assert result["status"] != "OK" and not result["compatible"] and result["pair"] is None
        assert len(previews) == len(SUPPORTED)

        # One match per side but a genuine scorer conflict. The HTTP endpoint
        # must decide this, without consulting the expected-pair mapping.
        wrong = {**matches, "profiles": plans["TOOL_CALL"]["matches"]["profiles"]}
        result = await try_ops(client, workspace, {**plan, "matches": wrong})
        assert result == {"status": "INCOMPATIBLE", "pair": None, "compatible": False}
        assert len(previews) == len(SUPPORTED) + 1

    async with db_factory() as session:
        for model in (EvaluationExperiment, EvaluationExperimentHoldoutExposure):
            count = select(func.count()).select_from(model).where(model.workspace_id == workspace)
            assert await session.scalar(count) == 0
