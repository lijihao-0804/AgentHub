"""Lose the worker after a real AgentRun commits, before its case settles."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.metrics import evaluate_case
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
)
from packages.evaluation.runner import ExperimentRunner, _RunExecutionPolicy
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration import test_m7c_experiment_runner as base

db_factory = base.db_factory
migrated_database = base.migrated_database
pytestmark = base.pytestmark


@pytest.mark.asyncio
async def test_terminal_agent_recovery_matches_live_scoring_and_budget(db_factory):
    async with db_factory() as session:
        seed = await base._seed(session, label=f"e3-{uuid4().hex}")
        run = await base._ready_run(
            session, seed, category="KNOWLEDGE_QA", case_count=1, repetitions=2
        )
    gateway = base.ScriptedGateway(
        [
            ModelResponse(
                content="answer-case-0",
                provider="fake",
                model="frozen-model-a",
                usage=ModelUsage(
                    input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0
                ),
            )
        ]
    )

    async def context_factory(_run):
        return base._manager_context(seed)

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(db_factory, model_gateway_factory=lambda _: gateway, **run_policies()),
        context_factory,
    )
    runner = ExperimentRunner(
        db_factory, driver=driver, build_identity_provider=StaticBuildIdentityProvider("1" * 40)
    )
    async with db_factory() as session:
        await runner.prepare_run(session, run_id=run.id)
        assert await runner.claim_run(session, run_id=run.id, owner="old", lease_seconds=120)
        old = await session.get(EvaluationExperimentRun, run.id)
        old_fence = dict(run_id=run.id, owner="old", generation=old.lease_generation)
        control = await runner.claim_case(session, **old_fence)
        item = await session.get(EvaluationDatasetItem, control.dataset_item_id)
    live = await runner._drive_case(old, control, asyncio.Event())
    async with db_factory() as session:
        assert await runner.complete_case(
            session, case_id=control.id, observation=live, **old_fence
        )
        interrupted = await runner.claim_case(session, **old_fence)
        assert interrupted.experiment_variant_id == control.experiment_variant_id
    lost = await runner._drive_case(old, interrupted, asyncio.Event())
    async with db_factory() as session:
        pending = await session.get(EvaluationExperimentCaseResult, interrupted.id)
        assert pending.status == "RUNNING" and pending.agent_run_id == lost.agent_run_id
        expired = await session.get(EvaluationExperimentRun, run.id)
        expired.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    replacement = ExperimentRunner(
        db_factory, build_identity_provider=StaticBuildIdentityProvider("1" * 40)
    )
    async with db_factory() as session:
        assert await replacement.claim_run(session, run_id=run.id, owner="new", lease_seconds=120)
        current = await session.get(EvaluationExperimentRun, run.id)
        fence = dict(run_id=run.id, owner="new", generation=current.lease_generation)
        await replacement._validate_execution_plan(session, run_id=run.id)
        assert not await runner.complete_case(
            session, case_id=interrupted.id, observation=lost, **old_fence
        )
        await replacement.recover_inflight_cases(session, **fence)
        await replacement.recover_inflight_cases(session, **fence)
        assert not await replacement.complete_case(
            session, case_id=interrupted.id, observation=lost, **fence
        )

    async with db_factory() as session:
        first = await session.get(EvaluationExperimentCaseResult, control.id)
        second = await session.get(EvaluationExperimentCaseResult, interrupted.id)
        assert first.status == second.status == "SUCCEEDED"
        assert second.latency_ms is None
        assert second.observation["trajectory_steps"] == lost.observation["trajectory_steps"]
        for key in (
            "answer_hash",
            "normalized_answer_hash",
            "failure_taxonomy",
            "model_attempts",
            "model_attempt_collection_complete",
            "aggregate_tokens_complete",
            "cost_status",
        ):
            assert first.observation[key] == second.observation[key]
        for row in (first, second):
            scores = evaluate_case(item.category, item.expected, row.observation)
            assert scores["task_success"].value == 1
            assert (row.input_tokens, row.output_tokens, row.total_tokens) == (10, 5, 15)
            assert row.cost_amount == Decimal("0.00000200") and row.cost_currency == "USD"
            assert row.observation["model_attempts"][0]["model"] == "frozen-model-a"
        cost, tokens = await replacement._run_usage(session, run_id=run.id)
        assert (cost, tokens) == (Decimal("0.00000400"), 30)
        for limit, expected in [(31, None), (30, "EVALUATION_RUN_MAX_TOKENS")]:
            assert (
                replacement._budget_reason(
                    _RunExecutionPolicy(max_tokens=limit, max_cost_amount=Decimal("0.000005")),
                    started_at=current.started_at,
                    cost=cost,
                    tokens=tokens,
                    now=datetime.now(UTC),
                )
                == expected
            )
    assert len(gateway.requests) == 2
