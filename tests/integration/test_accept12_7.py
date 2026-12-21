"""F11 isolated PostgreSQL cancellation after retained interactive evidence."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import runner as runner_module
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle
from packages.evaluation.interactive_observation import observation_envelope
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    InteractiveEpisode,
)
from packages.evaluation.runner import (
    CaseExecutionObservation,
    ExperimentRunner,
    reconcile_experiment_runs,
)
from tests.integration.test_ae6b_recovery import _mark_run_succeeded
from tests.integration.test_m7c_experiment_runner import db_factory, migrated_database
from tests.support import ae6b_lifecycle as fixtures

__all__ = ["db_factory", "migrated_database"]
pytestmark = pytest.mark.integration


async def _expire_during_finish(db_factory, patch, runner, identity, window):
    async with db_factory() as blocker, db_factory() as worker:
        parent = await blocker.get(
            EvaluationExperimentRun, identity.run_id, with_for_update=window == "parent"
        )
        if window == "case":
            await blocker.get(
                EvaluationExperimentCaseResult, identity.case_id, with_for_update=True
            )
        now = parent.lease_expires_at - timedelta(seconds=1)
        patch.setattr(runner_module, "_now", lambda: now)
        if window == "flush":
            flush = worker.flush

            async def expire_after_flush(*args, **kwargs):
                nonlocal now
                await flush(*args, **kwargs)
                if (
                    await worker.get(EvaluationExperimentRun, identity.run_id)
                ).status == "CANCELLED":
                    now += timedelta(seconds=2)

            patch.setattr(worker, "flush", expire_after_flush)
        task = asyncio.create_task(
            runner._finish_run(
                worker, run_id=identity.run_id, owner=identity.owner, generation=identity.generation
            )
        )
        try:
            if window != "flush":
                async with asyncio.timeout(5):
                    while not await blocker.scalar(
                        text(
                            "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                        )
                    ):
                        await asyncio.sleep(0.02)
                now += timedelta(seconds=2)
        finally:
            await blocker.rollback()
            result = await task
        assert result is False
        assert not worker.in_transaction()
    async with db_factory() as check:
        run = await check.get(EvaluationExperimentRun, identity.run_id)
        case = await check.get(EvaluationExperimentCaseResult, identity.case_id)
        assert run.status == "CANCEL_REQUESTED" and run.lease_owner == identity.owner
        assert run.lease_generation == identity.generation and run.completed_at is None
        assert case.status == "RUNNING" and case.completed_at is None
        assert case.cost_amount is case.total_tokens is None


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["live", "stale", "parent", "case", "flush"])
async def test_cancel_after_retention(db_factory, monkeypatch, window):
    stale = window == "stale"
    seed = fixtures._seed

    async def single_attempt_seed(session, **kwargs):
        base = await seed(session, **kwargs)
        version = base["version"]
        spec = version.resolved_spec
        version.resolved_spec = {
            **spec,
            "model": {**spec["model"], "retry_policy": {"max_attempts": 1}},
        }
        version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
        await session.commit()
        return base

    # Configure the synthetic model before freezing the variant.
    monkeypatch.setattr(fixtures, "_seed", single_attempt_seed)
    (owned,) = await fixtures.create_owned_lifecycle_cases(db_factory, repetitions=1)
    identity = owned.identity
    lifecycle = InteractiveLifecycle(db_factory)
    await fixtures.reserve_episode(lifecycle, owned)
    episode = await lifecycle.create_fixture(identity)
    bound = await fixtures.create_bound_episode_turn(db_factory, owned, episode, opening="Hello")
    await lifecycle.dispatch(identity, turn_index=0)
    await _mark_run_succeeded(
        db_factory, workspace_id=identity.workspace_id, run_id=bound.run.id, final_output="Done"
    )
    await lifecycle.record_turn(
        identity,
        turn_index=0,
        evidence={
            "run_id": str(bound.run.id),
            "thread_turn_id": str(bound.turn.id),
            "observed_agent_status": "SUCCEEDED",
            "failure_code": None,
        },
    )
    assertion = {"passed": True, "source": "support_fixture.assert_state"}
    await lifecycle.retain_assertion(identity, assertion=assertion, source=assertion["source"])
    envelope = observation_envelope(
        CaseExecutionObservation(
            observation={
                "category": "INTERACTIVE",
                "executed_turn_count": 1,
                "turns": [{"turn_index": 0, "status": "SUCCEEDED"}],
                "environment": {"assertion": assertion},
                "observed_agent_status": "SUCCEEDED",
            },
            agent_run_id=bound.run.id,
            input_tokens=8,
            output_tokens=4,
            total_tokens=12,
            cached_tokens=None if stale else 0,
            aggregate_tokens_complete=True,
            aggregate_billing_complete=not stale,
            cost_amount=Decimal("0.01"),
            cost_currency="CNY",
        )
    )
    await lifecycle.retain_observation(identity, envelope=envelope)
    runner = ExperimentRunner(db_factory)
    async with db_factory() as session:
        assert await runner.cancel(session, run_id=identity.run_id)
    if window in {"parent", "case", "flush"}:
        with monkeypatch.context() as patch:
            await _expire_during_finish(db_factory, patch, runner, identity, window)
    async with db_factory() as session:
        if window != "live":
            run = await session.get(EvaluationExperimentRun, identity.run_id)
            run.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        else:
            assert await runner._finish_run(
                session,
                run_id=identity.run_id,
                owner=identity.owner,
                generation=identity.generation,
            )
    if window != "live":
        settings = SimpleNamespace(
            evaluation_enqueue_grace_seconds=60, evaluation_reconciliation_batch_size=20
        )
        assert await reconcile_experiment_runs(db_factory, queue=None, settings=settings) == ()
        async with db_factory() as session:
            settled = await session.get(EvaluationExperimentCaseResult, identity.case_id)
            first_completion = settled.completed_at
            assert not await runner._finish_run(
                session,
                run_id=identity.run_id,
                owner=identity.owner,
                generation=identity.generation,
            )
        assert await reconcile_experiment_runs(db_factory, queue=None, settings=settings) == ()

    async with db_factory() as session:
        case = await session.get(EvaluationExperimentCaseResult, identity.case_id)
        run = await session.get(EvaluationExperimentRun, identity.run_id)
        retained = await session.get(InteractiveEpisode, identity.case_id)
        assert retained.observation_envelope == envelope
        assert run.status == case.status == "CANCELLED"
        if window != "live":
            assert case.completed_at == first_completion and first_completion is not None
        assert case.failure_code == "EVALUATION_INTERACTIVE_CANCELLED"
        assert case.observation["execution_complete"] is False
        assert case.observation["stop_reason"] == "cancelled"
        assert (case.input_tokens, case.output_tokens, case.total_tokens) == (8, 4, 12)
        metrics = EvaluationMetricsService()._variant_metrics([(case, owned.item, owned.variant)])
        assert metrics["total_tokens"]["value"] == 12
        assert metrics["unknown_usage_count"]["value"] == 0
        assert "total_cost_CNY" not in metrics
        if stale:
            assert case.cost_amount is case.cost_currency is case.cached_tokens is None
            assert case.observation["cost_status"] == "AGGREGATE_BILLING_INCOMPLETE"
            assert "total_cost_USD" not in metrics
        else:
            assert case.cost_amount == Decimal("0.00000160")
            assert case.cost_currency == "USD"
            assert Decimal(metrics["total_cost_USD"]["value"]) == case.cost_amount
