"""Synthetic cancellation boundaries, without a database or a provider."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.interactive_transitions import InteractiveRunTransitions
from packages.agent_runtime.models import AgentRun
from packages.approvals.models import Approval
from packages.evaluation.runner import ExperimentRunner, InteractiveLifecycle

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("linked", [False, True])
async def test_live_cancel_retains_interactive_recovery(monkeypatch, linked):
    session = AsyncMock(spec=AsyncSession)
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        lease_owner="live",
        lease_generation=2,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        status="CANCEL_REQUESTED",
    )
    case = SimpleNamespace(
        id=uuid4(),
        workspace_id=run.workspace_id,
        dataset_item_id=uuid4(),
        agent_run_id=uuid4() if linked else None,
        status="RUNNING",
    )
    session.scalar.side_effect = [run, None, SimpleNamespace(category="INTERACTIVE")]
    session.get.return_value = case
    rows = Mock()
    rows.scalars.return_value = [case.id]
    session.execute.return_value = rows
    recover = AsyncMock(
        return_value={
            "cleanup_status": "CLEANUP_BLOCKED",
            "turns": [{"turn_index": 0}],
        }
    )
    monkeypatch.setattr(InteractiveLifecycle, "recover_case", recover)
    runner = ExperimentRunner(AsyncMock())
    assert await runner._finish_run(session, run_id=run.id, owner="live", generation=2)
    assert "agent_run_id IS NOT NULL" not in str(session.execute.await_args_list[0].args[0])
    recover.assert_awaited_once_with(session, case, cancelled=True)
    assert case.status == run.status == "CANCELLED"
    assert case.failure_code == "EVALUATION_INTERACTIVE_CANCELLED"
    assert case.observation["environment_lifecycle_status"] == "CLEANUP_BLOCKED"
    assert case.observation["turns"] == [{"turn_index": 0}]
    session.commit.assert_awaited_once()


async def test_cleanup_locks_decisions_and_preserves_prior_claim():
    session = AsyncMock(spec=AsyncSession)
    rows = Mock()
    session.execute.return_value = rows
    pending, prior = [
        Approval(
            decision_status="PENDING", execution_status="NOT_STARTED", execution_attempt_count=count
        )
        for count in (0, 1)
    ]
    rows.scalars.return_value = [pending, prior]
    await InteractiveLifecycle(AsyncMock())._cancel_pending_approvals(
        session, workspace_id=uuid4(), run_ids=(uuid4(),)
    )
    assert pending.decision_status == "CANCELLED"
    assert prior.decision_status == "PENDING"
    assert "FOR UPDATE" in str(session.execute.await_args.args[0])
    session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    ("decision", "fault"),
    [
        ("PENDING", None),
        ("APPROVED", None),
        ("APPROVED", "flush"),
        ("PENDING", "unknown"),
        ("APPROVED", "binding"),
    ],
)
async def test_cancel_second_turn_wait_once(decision, fault):
    from packages.evaluation.interactive_lifecycle import _plain_input_hash
    from packages.evaluation.models import InteractiveEpisodeTurn

    session = AsyncMock(spec=AsyncSession)
    lifecycle = InteractiveLifecycle(AsyncMock())
    ws, thread, actor = uuid4(), uuid4(), uuid4()
    parent = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        created_by=actor,
        status="CANCEL_REQUESTED",
        execution_policy_version_id=uuid4(),
    )
    case = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        experiment_run_id=parent.id,
        agent_run_id=uuid4(),
        status="RUNNING",
    )
    episode = SimpleNamespace(workspace_id=ws, thread_id=thread, reserved_thread_id=thread)
    variant = SimpleNamespace(
        workspace_id=ws,
        agent_version_id=uuid4(),
        resolved_spec_hash="a" * 64,
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
    )
    agent = AgentRun(
        **vars(variant),
        id=uuid4(),
        created_by=actor,
        thread_id=thread,
        thread_turn_id=uuid4(),
        input_text="synthetic",
        status="WAITING_APPROVAL",
        waiting_approval_id=uuid4(),
        resume_pending=decision == "APPROVED",
    )
    approval = Approval(
        id=agent.waiting_approval_id,
        workspace_id=ws,
        requested_by=actor,
        agent_version_id=agent.agent_version_id,
        run_id=agent.id,
        decision_status=decision,
        execution_status="NOT_STARTED",
        execution_attempt_count=0,
    )
    linked = SimpleNamespace(
        id=agent.thread_turn_id,
        thread_id=thread,
        agent_run_id=agent.id,
        user_input=agent.input_text,
        input_hash=_plain_input_hash(agent.input_text),
    )
    turn = InteractiveEpisodeTurn(
        workspace_id=ws,
        case_id=case.id,
        turn_index=1,
        agent_run_id=agent.id,
        thread_turn_id=linked.id,
        input_hash=linked.input_hash,
        dispatch_status="DISPATCH_INTENT",
    )
    lifecycle._case_variant = AsyncMock(return_value=variant)
    lifecycle._has_unknown_execution = AsyncMock(return_value=fault == "unknown")
    if fault == "flush":
        # Exercise the actual Session.new / rollback boundary without a DB.
        async with AsyncSession() as outer:
            outer.scalar = AsyncMock(side_effect=[parent, thread, linked, agent, uuid4(), None])
            outer.scalars = AsyncMock(return_value=[approval])
            outer.flush = AsyncMock(side_effect=RuntimeError("event flush failed"))
            with pytest.raises(RuntimeError, match="event flush failed"):
                await lifecycle._recover_unbound_objects(outer, case, episode, [turn])
            [pending] = outer.new
            assert pending.agent_run_id == agent.id
            assert pending.event_type == "run.cancelled"
            assert outer.in_transaction()
            await outer.rollback()
            assert not outer.new and not outer.in_transaction()
        return
    if fault:
        session.scalar.side_effect = [parent, thread, linked, agent, None]
        await lifecycle._recover_unbound_objects(session, case, episode, [turn])
        assert agent.status == "WAITING_APPROVAL"
        assert approval.decision_status == decision
        assert turn.dispatch_status == "DISPATCH_INTENT"
        session.add.assert_not_called()
        session.flush.assert_not_awaited()
        return
    session.scalars.return_value = [approval]
    for _ in range(2):
        session.scalar.side_effect = [parent, thread, linked, agent, uuid4(), None]
        await lifecycle._recover_unbound_objects(session, case, episode, [turn])
        assert agent.status == "CANCELLED"
        assert not agent.resume_pending and agent.waiting_approval_id is None
        assert approval.decision_status == ("CANCELLED" if decision == "PENDING" else decision)
        assert turn.dispatch_status == "TERMINAL"
    session.add.assert_called_once()
    event = session.add.call_args.args[0]
    assert event.agent_run_id == agent.id and event.event_type == "run.cancelled"
    session.flush.assert_awaited_once()
    session.rollback.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("operation", ["mark_unknown", "fence_expired", "cancel_drafts"])
@pytest.mark.parametrize("won", [False, True])
async def test_only_changed_runs_publish_terminal_events_in_outer_transaction(operation, won):
    now = datetime.now(UTC)
    ws = uuid4()
    batch = operation == "cancel_drafts"
    expired = operation == "fence_expired"
    original = AgentRun(
        id=uuid4(),
        workspace_id=ws,
        status="RUNNING" if expired else "SUCCEEDED",
        execution_owner="old" if expired else None,
        execution_lease_expires_at=now,
    )
    changed = AgentRun(
        id=original.id,
        workspace_id=ws,
        agent_version_id=uuid4(),
        status="CANCELLED" if batch else "NEEDS_ATTENTION",
        failure_code=None if batch else "RETAINED_FAILURE",
        model_step_count=3,
        tool_call_count=1,
    )
    method = getattr(InteractiveRunTransitions(), operation)
    # Only one draft survives the owner and subtask predicates. A replay
    # either misses the CAS or finds the already escalated locked Run.
    async with AsyncSession() as outer:
        outer.commit = AsyncMock()
        outer.scalars = AsyncMock(side_effect=[[changed] if won else [], []])
        outer.scalar = AsyncMock(
            side_effect=[None] if batch else [changed if won else None, None, None]
        )
        for attempt in range(2):
            if batch:
                ids = await method(outer, workspace_id=ws, run_ids=[original.id, uuid4()], now=now)
                assert ids == ({changed.id} if won and not attempt else set())
            else:
                result = await method(
                    outer, workspace_id=ws, run=changed if attempt and won else original, now=now
                )
                assert result == (won and (not attempt or not expired))
        if won:
            [event] = outer.new
            assert event.agent_run_id == original.id and event.workspace_id == ws
            assert event.event_type == ("run.cancelled" if batch else "run.failed")
            assert event.payload["status"] == changed.status
            assert event.payload["model_step_count"] == 3
            if not batch:
                assert event.payload["failure_code"] == changed.failure_code
            assert outer.in_transaction()
        else:
            assert not outer.new
        outer.commit.assert_not_awaited()
        await outer.rollback()
        assert not outer.new


async def test_second_draft_event_failure_propagates_and_outer_rollback_discards_first():
    ws = uuid4()
    drafts = [
        AgentRun(id=uuid4(), workspace_id=ws, agent_version_id=uuid4(), status="CANCELLED")
        for _ in range(2)
    ]
    async with AsyncSession() as outer:
        outer.scalars = AsyncMock(return_value=drafts)
        outer.scalar = AsyncMock(side_effect=[None, RuntimeError("event lookup failed")])
        with pytest.raises(RuntimeError, match="event lookup failed"):
            await InteractiveRunTransitions().cancel_drafts(
                outer, workspace_id=ws, run_ids=[r.id for r in drafts], now=datetime.now(UTC)
            )
        [first] = outer.new
        assert first.agent_run_id == drafts[0].id and first.event_type == "run.cancelled"
        assert outer.in_transaction()
        await outer.rollback()
        assert not outer.new and not outer.in_transaction()
