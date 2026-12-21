"""No database or provider is needed to verify interactive cancellation fences."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.interactive_driver import InteractiveScenarioDriver
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity, InteractiveLifecycle

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("blocked", "status", "followup"),
    [(True, "CANCELLED", False), (False, "CANCELLED", True), (False, "NEEDS_ATTENTION", False)],
)
async def test_only_unblocked_cancellation_allows_reconfirmation(blocked, status, followup):
    context = SimpleNamespace(workspace_id="w", user_id="u", permissions={"evaluation_run"})
    runtime = AsyncMock()
    runtime.cancel.return_value = SimpleNamespace(status=status)
    driver = InteractiveScenarioDriver(
        SimpleNamespace(runtime=runtime),
        context_factory=AsyncMock(return_value=context),
        environment_factory=Mock(),
    )
    run_id = uuid4()
    _, allowed = await driver._cancel_waiting_approval(
        Mock(), context, run_id=run_id, blocked_approval_id=uuid4() if blocked else None
    )
    assert allowed is followup
    runtime.cancel.assert_awaited_once_with(context, run_id=run_id)
    runtime.resume.assert_not_awaited()

    context.permissions.clear()
    with pytest.raises(AgentHubError, match="revoked"):
        await driver._cancel_waiting_approval(
            Mock(), context, run_id=run_id, blocked_approval_id=uuid4()
        )
    assert runtime.cancel.await_count == 1


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"decision_status": "APPROVED"},
        {"execution_attempt_count": 1},
        {"claimed_at": datetime.now(UTC)},
        {"dispatch_started_at": datetime.now(UTC)},
        {"executed_at": datetime.now(UTC)},
        {"execution_status": "UNKNOWN_OUTCOME"},
    ],
)
async def test_blocked_turn_requires_cancelled_never_claimed_evidence(change):
    identity = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "worker", 1)
    session = AsyncMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    transitions = AsyncMock()
    lifecycle = InteractiveLifecycle(lambda: session, run_transitions=transitions)
    episode = SimpleNamespace(execution_status="RUNNING", cleanup_status="PENDING")
    run = SimpleNamespace(id=uuid4(), status="CANCELLED", failure_code=None)
    turn = SimpleNamespace(
        evidence_hash=None, dispatch_status="DISPATCH_INTENT", agent_run_id=run.id
    )
    approval = SimpleNamespace(
        id=uuid4(),
        decision_status="CANCELLED",
        execution_status="NOT_STARTED",
        execution_attempt_count=0,
        claimed_at=None,
        dispatch_started_at=None,
        executed_at=None,
    )
    vars(approval).update(change)
    unknown = approval.execution_status == "UNKNOWN_OUTCOME"
    session.scalar.side_effect = [run, approval]
    lifecycle._lock_current_episode = AsyncMock(return_value=(None, None, episode))
    lifecycle._turn_for_update = AsyncMock(return_value=turn)
    lifecycle._has_unknown_execution = AsyncMock(return_value=unknown)
    record = lifecycle.record_turn(
        identity, turn_index=0, evidence={"status": "CANCELLED"}, blocked_approval_id=approval.id
    )
    if change and not unknown:
        with pytest.raises(AgentHubError) as error:
            await record
        assert error.value.code == "EVALUATION_INTERACTIVE_RECOVERY_REQUIRED"
        session.commit.assert_not_awaited()
        return
    await record
    session.commit.assert_awaited_once()
    if unknown:
        transitions.mark_unknown.assert_awaited_once()
        assert turn.dispatch_status == "UNKNOWN_OUTCOME"
        assert episode.execution_status == "RECOVERY_REQUIRED"
    else:
        assert turn.dispatch_status == "TERMINAL"
        assert turn.terminal_status == "CANCELLED"
        transitions.mark_unknown.assert_not_awaited()
