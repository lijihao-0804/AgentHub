import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import interactive_lifecycle as lifecycle
from packages.evaluation.models import (
    EvaluationExperimentRun,
    InteractiveEpisode,
    InteractiveEpisodeTurn,
)
from tests.integration.test_m7c_experiment_runner import db_factory, migrated_database
from tests.support.ae6b_lifecycle import (
    create_bound_episode_turn,
    create_owned_lifecycle_cases,
    fail_customer_mutation,
    reserve_episode,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_dispatch_loses_lease_while_waiting_for_turn(db_factory, monkeypatch):
    owned = (await create_owned_lifecycle_cases(db_factory, repetitions=1))[0]
    service = lifecycle.InteractiveLifecycle(db_factory)
    episode = await reserve_episode(service, owned)
    await service.create_fixture(owned.identity)
    await create_bound_episode_turn(db_factory, owned, episode, opening="lock wait")
    query = select(InteractiveEpisodeTurn).where(
        InteractiveEpisodeTurn.case_id == owned.identity.case_id
    )
    async with db_factory() as blocker:
        parent = await blocker.get(EvaluationExperimentRun, owned.identity.run_id)
        now = parent.lease_expires_at - timedelta(seconds=1)
        monkeypatch.setattr(lifecycle, "_now", lambda: now)
        assert (await blocker.scalar(query.with_for_update())).dispatch_status == "BOUND"
        dispatch = asyncio.create_task(service.dispatch(owned.identity, turn_index=0))
        try:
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
            (result,) = await asyncio.gather(dispatch, return_exceptions=True)
    assert isinstance(result, AgentHubError)
    assert result.code == "INTERACTIVE_EXECUTION_FENCE_INVALID"
    async with db_factory() as session:
        turn = await session.scalar(query)
        assert turn.dispatch_status == "BOUND"
        assert turn.dispatch_intent_at is None


async def test_repeat_cleanup_failure_persists_retry_and_continues(db_factory):
    cases = await create_owned_lifecycle_cases(db_factory, workspace_count=2, repetitions=1)
    first, second = sorted(cases, key=lambda case: case.identity.workspace_id)
    service = lifecycle.InteractiveLifecycle(db_factory)
    for owned in cases:
        await reserve_episode(service, owned)
        await service.create_fixture(owned.identity)
        await service.terminate(owned.identity, reason="test_cleanup")
    async with fail_customer_mutation(
        db_factory, workspace_id=first.identity.workspace_id, operation="delete"
    ):
        assert await service.cleanup(first.identity) == "TEARDOWN_FAILED"
        async with db_factory() as session:
            failed = await session.get(InteractiveEpisode, first.identity.case_id)
            attempts = failed.cleanup_attempts
            start = datetime.now(UTC)
            failed.cleanup_next_attempt_at = start - timedelta(seconds=1)
            await session.commit()
        assert await service.reconcile_cleanup(limit=1000) >= 2
    async with db_factory() as session:
        failed = await session.get(InteractiveEpisode, first.identity.case_id)
        other = await session.get(InteractiveEpisode, second.identity.case_id)
        assert failed.cleanup_status == "TEARDOWN_FAILED"
        assert failed.cleanup_error == "INTERACTIVE_CLEANUP_FAILED"
        assert failed.cleanup_attempts == attempts + 1
        assert failed.cleanup_next_attempt_at > start
        assert other.cleanup_status == "TEARDOWN_COMPLETE"
