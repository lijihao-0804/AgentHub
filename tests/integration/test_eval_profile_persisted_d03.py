"""D03: profile-driven scoring persists PROFILE MetricResult records (real PG)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationMetricResult
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService, get_template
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
from tests.integration.test_m7ef_ablation_release_gate import _CountingDriver, _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_profile_scoring_persisted_to_metric_snapshot(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"d03-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        profile_service = EvaluationProfileService(session)
        version = await profile_service.create_draft(
            workspace_id=ws,
            created_by=user,
            name=f"prof-{uuid4().hex}",
            config=get_template("RESEARCH_QA"),
        )
        await profile_service.publish(workspace_id=ws, version_id=version.id)
        run, _baseline, _candidate, context = await _release_run(
            session, base, profile_version_id=version.id, category="KNOWLEDGE_QA"
        )
        await session.commit()
    await ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(run_id=run.id, owner="d03", settings=Settings(testing=True))
    async with db_factory() as session:
        await EvaluationMetricsService().materialize_metrics(
            session, context=context, run_id=run.id
        )
        profile_rows = list(
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.workspace_id == ws,
                    EvaluationMetricResult.experiment_run_id == run.id,
                    EvaluationMetricResult.dimension == "PROFILE",
                )
            )
        )
        names = {row.metric_name for row in profile_rows}
        assert "profile_task_success_rate" in names
        assert "profile_case_count" in names
        assert all(row.evaluator_version == "profile-v1" for row in profile_rows)
        # Historical LEGACY metrics remain persisted alongside (VARIANT dimension).
        legacy_rows = list(
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.workspace_id == ws,
                    EvaluationMetricResult.experiment_run_id == run.id,
                    EvaluationMetricResult.dimension == "VARIANT",
                )
            )
        )
        assert legacy_rows, "legacy metric records must be unchanged/present"
        assert any(row.metric_name == "profile_task_success_rate" for row in legacy_rows)
        comparison = await EvaluationMetricsService().create_comparison(
            session,
            context=context,
            run_id=run.id,
            baseline_variant_id=_baseline.id,
            candidate_variant_id=_candidate.id,
        )
        assert "profile_task_success_rate" in comparison.metrics
