from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from benchmarks.evaluation import runner
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.models import (
    EvaluationExperimentComparison,
    EvaluationReleaseGateDecision,
    EvaluationReleaseGatePolicy,
)

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not TEST_DATABASE_URL,
        reason="Set AGENTHUB_TEST_DATABASE_URL to run M7-H PostgreSQL integration tests.",
    ),
]


@pytest.fixture(scope="module")
def migrated_database() -> None:
    previous = os.environ.get("AGENTHUB_DATABASE_URL")
    os.environ["AGENTHUB_DATABASE_URL"] = TEST_DATABASE_URL
    get_settings.cache_clear()
    try:
        command.upgrade(Config(str(Path("alembic.ini"))), "head")
        yield
    finally:
        if previous is None:
            os.environ.pop("AGENTHUB_DATABASE_URL", None)
        else:
            os.environ["AGENTHUB_DATABASE_URL"] = previous
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_m7h_full_unified_deterministic_acceptance(
    migrated_database: None, monkeypatch
) -> None:
    # Capture the actual comparison before the public report strips internal IDs.
    execute = runner._execute_run
    holdouts = []

    async def observe(factory, *, run, **kwargs):
        report = await execute(factory, run=run, **kwargs)
        if run.split == "HOLDOUT":
            holdouts.append((run.workspace_id, run.id, report["_comparison_id"]))
        return report

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_execute_run", observe)
        result = await runner.run_formal_chain(TEST_DATABASE_URL)
    ((workspace_id, run_id, comparison_id),) = holdouts

    assert result["status"] == "PASS"
    assert result["deterministic_conformance_only"] is True
    assert result["real_provider_eval"] == "NOT_RUN"
    assert result["dataset"]["case_count"] == 100
    assert result["dataset"]["split_counts"] == {"DEV": 70, "HOLDOUT": 30}
    assert len(result["dataset"]["category_counts"]) == 7

    dev = result["formal_pipeline"]["dev"]
    holdout = result["formal_pipeline"]["holdout"]
    assert dev["execution_count"] == 140
    assert dev["comparison_status"] == "COMPLETE"
    assert dev["complete_pairs"] == 70
    assert dev["incomplete_pairs"] == 0
    assert dev["ablation_factor"] == "PROMPT"
    assert holdout["execution_count"] == 60
    assert holdout["comparison_status"] == "COMPLETE"
    assert holdout["complete_pairs"] == 30
    assert holdout["incomplete_pairs"] == 0
    assert holdout["ablation_factor"] == "PROMPT"
    assert result["formal_pipeline"]["holdout_exposure_count"] == 1
    assert result["formal_pipeline"]["release_gate"]["status"] == "PASS"

    # Check the report against committed holdout evidence in a fresh session.
    gate = result["formal_pipeline"]["release_gate"]
    engine, factory = create_database(runner._async_database_url(TEST_DATABASE_URL))
    try:
        async with factory() as session:
            decision, policy = (
                await session.execute(
                    select(EvaluationReleaseGateDecision, EvaluationReleaseGatePolicy)
                    .join(
                        EvaluationReleaseGatePolicy,
                        EvaluationReleaseGatePolicy.id == EvaluationReleaseGateDecision.policy_id,
                    )
                    .join(
                        EvaluationExperimentComparison,
                        EvaluationExperimentComparison.id
                        == EvaluationReleaseGateDecision.comparison_id,
                    )
                    .where(
                        EvaluationReleaseGateDecision.workspace_id == workspace_id,
                        EvaluationReleaseGateDecision.comparison_id == comparison_id,
                        EvaluationReleaseGateDecision.decision_hash == gate["decision_hash"],
                        EvaluationExperimentComparison.workspace_id == workspace_id,
                        EvaluationExperimentComparison.experiment_run_id == run_id,
                        EvaluationExperimentComparison.comparison_hash
                        == holdout["comparison_hash"],
                    )
                )
            ).one()
            assert decision.status == gate["status"]
            assert decision.policy_hash == policy.policy_hash == gate["policy_hash"]
            assert decision.comparison_hash == holdout["comparison_hash"]
            assert decision.workspace_id == policy.workspace_id
    finally:
        await engine.dispose()
