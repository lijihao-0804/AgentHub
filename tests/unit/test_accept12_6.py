from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import make_transient_to_detached

from packages.evaluation import interactive_lifecycle as lifecycle

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("budgeted", [False, True])
async def test_dispatch_expires_during_last_wait(monkeypatch, budgeted):
    now = datetime.now(UTC)
    identity = Row(
        workspace_id=uuid4(), case_id=uuid4(), run_id=uuid4(), owner="worker", generation=1
    )
    parent = Row(created_by=uuid4(), lease_expires_at=now + timedelta(seconds=1))
    episode = Row(
        workspace_id=identity.workspace_id,
        execution_status="PREPARING",
        cleanup_status="PENDING",
        thread_id=uuid4(),
    )
    episode.reserved_thread_id = episode.thread_id
    turn = Row(
        dispatch_status="BOUND",
        thread_turn_id=uuid4(),
        agent_run_id=uuid4(),
        client_token="token",
        input_hash="hash",
    )
    thread_turn = Row(
        id=turn.thread_turn_id,
        thread_id=episode.thread_id,
        client_token=turn.client_token,
        agent_run_id=turn.agent_run_id,
    )
    run = Row(
        id=turn.agent_run_id,
        thread_id=episode.thread_id,
        thread_turn_id=thread_turn.id,
        created_by=parent.created_by,
        status="RUNNING",
        input_text="input",
    )
    session = AsyncMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    service = lifecycle.InteractiveLifecycle(lambda: session)
    service._lock_current_episode = AsyncMock(return_value=(parent, Row(), episode))
    service._turn_for_update = AsyncMock(return_value=turn)
    service._case_variant = AsyncMock()
    service._agent_run_matches_frozen_variant = MagicMock(return_value=True)
    service._input_matches_reserved_turn = MagicMock(return_value=True)
    monkeypatch.setattr(lifecycle, "_now", lambda: now)

    async def wait(*args, **kwargs):
        nonlocal now
        now += timedelta(seconds=2)

    async def lock(statement):
        if statement.column_descriptions[0]["entity"] is lifecycle.AgentThread:
            return episode.thread_id
        if statement.column_descriptions[0]["entity"] is lifecycle.ThreadTurn:
            return thread_turn
        if not budgeted:
            await wait()
        return run

    session.scalar.side_effect = lock
    budget = None
    if budgeted:
        budget = Row(proof=Row(currency="USD"), limit=1)
        ledger = AsyncMock()
        ledger.get_account.return_value = Row(
            case_id=identity.case_id, currency="USD", limit_amount=1
        )
        ledger.create_case_run_binding.side_effect = wait
        monkeypatch.setattr(lifecycle, "CaseBudgetLedger", lambda: ledger)

    with pytest.raises(lifecycle.AgentHubError) as caught:
        await service.dispatch(identity, turn_index=0, budget=budget)
    assert caught.value.code == "INTERACTIVE_EXECUTION_FENCE_INVALID"
    assert turn.dispatch_status == "BOUND"
    assert episode.execution_status == "PREPARING"
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()


async def test_cleanup_records_failure_after_real_session_rollback():
    run_id = uuid4()
    parent = lifecycle.EvaluationExperimentRun(id=run_id)
    make_transient_to_detached(parent)
    session = AsyncSession(expire_on_commit=False)
    parent = await session.merge(parent, load=False)
    case = Row(experiment_run_id=run_id)
    episode = Row(
        workspace_id=uuid4(),
        case_id=uuid4(),
        cleanup_status="TEARDOWN_FAILED",
        cleanup_next_attempt_at=None,
        observation_envelope=None,
        execution_status="TERMINATED",
    )
    discovery = AsyncMock(spec=AsyncSession)
    discovery.__aenter__.return_value = discovery
    discovery.scalars.return_value = [episode]
    session.scalar = AsyncMock(side_effect=[case, parent, case, episode])
    service = lifecycle.InteractiveLifecycle(MagicMock(side_effect=[discovery, session]))
    service._cleanup_episode_in_session = AsyncMock(side_effect=RuntimeError("injected"))
    service._record_cleanup_failure_for_episode = AsyncMock()
    assert await service.reconcile_cleanup() == 1
    service._record_cleanup_failure_for_episode.assert_awaited_once_with(
        workspace_id=episode.workspace_id, case_id=episode.case_id, parent_run_id=run_id
    )
