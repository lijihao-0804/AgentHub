"""V2-6e integration: read-only evaluation platform endpoints on real backend."""

from __future__ import annotations

from uuid import uuid4

import pytest

from apps.api.app import create_app
from packages.core.config.settings import Settings
from packages.evaluation.calibration import CalibrationService
from packages.evaluation.env_registry import EnvironmentRegistryService
from packages.evaluation.history import ScoringRunService
from packages.evaluation.online import OnlineEvaluationService
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_eval_scoring_runs_v25 import _completed_dev_source
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_platform_readonly_endpoints(db_factory) -> None:
    settings = Settings(testing=True)
    async with db_factory() as session:
        base = await _seed(session, label=f"v26e-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        await OnlineEvaluationService(session).create_policy(
            workspace_id=ws, created_by=user, name="online-x", sample_rate_bps=0, salt="s"
        )
        await EnvironmentRegistryService(session).register(
            workspace_id=ws, created_by=user, name="env-x", kind="SUPPORT_FIXTURE", version="v1"
        )
        cal = CalibrationService(session)
        rubric = await cal.create_rubric(
            workspace_id=ws, created_by=user, name="rub-x", version="v1"
        )
        await cal.create_run(
            workspace_id=ws, rubric_version_id=rubric.id, judge_config={},
            dataset_hash="d" * 64, human_labels_version="l1",
        )
        source_run, digest = await _completed_dev_source(db_factory, session, base)
        await ScoringRunService(session).create_rescore(
            workspace_id=ws, source_experiment_run_id=source_run,
            method_version="scoring-v1", created_by=user, evidence_snapshot_hash=digest,
        )
        await session.commit()

    app = create_app(settings)
    app.state.db_session_factory = db_factory
    root = f"/api/v1/workspaces/{ws}/evaluation"
    async with _client(app, user, settings) as client:
        policies = await client.get(root + "/online-policies")
        assert policies.is_success, policies.text
        assert any(p["name"] == "online-x" for p in policies.json())
        envs = await client.get(root + "/environment-profiles")
        assert envs.is_success and any(e["name"] == "env-x" for e in envs.json())
        runs = await client.get(root + "/calibration-runs")
        assert runs.is_success and runs.json()
        scoring = await client.get(root + "/scoring-runs/" + str(source_run))
        assert scoring.is_success
        run = scoring.json()[0]
        assert run["revision"] == 1
        assert {
            "profile_version_id",
            "profile_hash",
            "evidence_snapshot_hash",
        } <= run.keys()
        assert "metrics_snapshot" not in run
        wrong = await client.get(
            f"/api/v1/workspaces/{uuid4()}/evaluation/online-policies"
        )
        assert wrong.status_code in {403, 404}
