"""V2-7 end-to-end: multi-scenario profile scoring + holdout budget + re-score in one flow."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.history import ScoringRunService
from packages.evaluation.history.holdout_service import HoldoutBudgetService
from packages.evaluation.scoring import (
    EvaluationProfileService,
    get_template,
    score_legacy_case,
)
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


async def test_v2_multi_scenario_chain(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v27-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id

        # 1. Versioned profiles for three scenarios are publishable.
        profile_service = EvaluationProfileService(session)
        for name in ("FACT_QA", "RESEARCH_QA", "TOOL_CALL"):
            version = await profile_service.create_draft(
                workspace_id=ws, created_by=user, name=f"{name}-{uuid4().hex}",
                config=get_template(name),
            )
            published = await profile_service.publish(workspace_id=ws, version_id=version.id)
            assert published.status == "PUBLISHED"
        await session.commit()

        # 2. Legacy-compatible scoring: pass and fail across a scenario.
        answer_hash = canonical_json_hash("Paris")
        good = score_legacy_case(
            "KNOWLEDGE_QA",
            {"answer": "Paris", "answer_hash": answer_hash},
            {"answer_hash": answer_hash},
        )
        assert good.task_success == "PASS"
        bad = score_legacy_case(
            "KNOWLEDGE_QA",
            {"answer": "Paris", "answer_hash": answer_hash},
            {"answer_hash": canonical_json_hash("London")},
        )
        assert bad.task_success == "FAIL"

        # 3. HOLDOUT exposure is budgeted.
        holdout = HoldoutBudgetService(session)
        dataset_version = uuid4()
        await holdout.create_budget(
            workspace_id=ws, dataset_version_id=dataset_version, release_cycle="R1",
            max_exposures=1, created_by=user,
        )
        consumed = await holdout.consume(
            workspace_id=ws, dataset_version_id=dataset_version, release_cycle="R1"
        )
        assert consumed.used_exposures == 1

        # 4. Re-score is append-only and requires evidence.
        source_run, digest = await _completed_dev_source(db_factory, session, base)
        rescore = ScoringRunService(session)
        first = await rescore.create_rescore(
            workspace_id=ws, source_experiment_run_id=source_run,
            method_version="scoring-v1", created_by=user, evidence_snapshot_hash=digest,
        )
        second = await rescore.create_rescore(
            workspace_id=ws, source_experiment_run_id=source_run,
            method_version="scoring-v2", created_by=user, evidence_snapshot_hash=digest,
        )
        assert first.revision == 1 and second.revision == 2
        assert second.supersedes_scoring_run_id == first.id
        await session.commit()
