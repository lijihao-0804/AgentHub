from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.approvals import service
from packages.core.errors.exceptions import AgentHubError

pytestmark = pytest.mark.asyncio


@pytest.fixture
def proposal():
    now = datetime.now(UTC)
    workspace, actor = uuid4(), uuid4()
    ctx = SimpleNamespace(workspace_id=str(workspace), user_id=str(actor), execution_origin="API")
    run = SimpleNamespace(
        id=uuid4(),
        created_by=actor,
        status="RUNNING",
        execution_owner="worker",
        execution_lease_expires_at=now + timedelta(seconds=30),
    )
    session = AsyncMock()
    session.add = Mock()
    session.__aenter__.return_value = session
    session.scalar.side_effect = [run, None, now]
    evidence = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(origin="API")))
    settings = SimpleNamespace(
        approval_webhook_workspace_id=workspace, approval_webhook_enabled=True, testing=False
    )
    svc = service.ApprovalService(lambda: session, settings=settings, approval_evidence=evidence)

    async def create(**kwargs):
        return await svc.create_or_get(
            ctx,
            run_id=run.id,
            agent_version_id=uuid4(),
            tool_revision_id=None,
            tool_identity="synthetic",
            arguments={},
            input_schema={},
            proposal_ordinal=1,
            **kwargs,
        )

    return run, session, now, create


async def test_missing_owner_cannot_create(proposal):
    _, session, _, create = proposal
    with pytest.raises(AgentHubError) as exc:
        await create()
    assert exc.value.code == "RUN_EXECUTION_LEASE_LOST"
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


async def test_lease_expires_during_personal_run_lookup(proposal):
    run, session, now, create = proposal
    session.get.return_value = None
    session.scalar.side_effect = [run, None, now, run.execution_lease_expires_at]
    with pytest.raises(AgentHubError) as exc:
        await create(owner="worker", definition=SimpleNamespace())
    assert exc.value.code == "RUN_EXECUTION_LEASE_LOST"
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("state", ["recovered", "replaced", "expired", "waiting", "valid"])
async def test_locked_run_controls_creation(proposal, state):
    run, session, now, create = proposal
    if state == "recovered":
        run.status = "NEEDS_ATTENTION"
        run.execution_owner = run.execution_lease_expires_at = None
    elif state == "replaced":
        run.execution_owner = "new"
    elif state == "expired":
        run.execution_lease_expires_at = now
    elif state == "waiting":
        run.status = "WAITING_APPROVAL"
    if state == "valid":
        row = await create(owner="worker")
        assert row.notification_status == "QUEUED"
        session.add.assert_called_once_with(row)
        session.commit.assert_awaited_once()
    else:
        with pytest.raises(AgentHubError) as exc:
            await create(owner="worker")
        assert exc.value.code == "RUN_EXECUTION_LEASE_LOST"
        session.add.assert_not_called()
        session.commit.assert_not_awaited()
    assert "FOR UPDATE" in str(session.scalar.await_args_list[0].args[0])


async def test_existing_action_is_read_only_after_recovery(proposal):
    run, session, _, create = proposal
    run.status = "NEEDS_ATTENTION"
    existing = object()
    session.scalar.side_effect = [run, existing]
    assert await create() is existing
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["CONFIRMED_NOT_EXECUTED", "CONFIRMED_SUCCEEDED"])
async def test_unknown_child_preserves_run_until_resolved(outcome):
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        status="NEEDS_ATTENTION",
        failure_code="ACTION_RECONCILIATION_REQUIRED",
        completed_at=now - timedelta(minutes=1),
        execution_owner=None,
        resume_pending=False,
        final_output="done",
        waiting_approval_id=None,
        subtask_checkpoints={"results": {"child": {"trace": {"unknown": True}}}},
    )
    session = AsyncMock()
    session.scalar.return_value = None  # No unresolved budget attempt.
    session.scalars.return_value = [
        SimpleNamespace(decision_status="APPROVED", execution_status=outcome)
    ]
    before = vars(run).copy()
    assert not await service._close_reconciled_run(session, run, now)
    assert vars(run) == before
    run.subtask_checkpoints = {}
    assert await service._close_reconciled_run(session, run, now)
    assert run.status == ("FAILED" if outcome == "CONFIRMED_NOT_EXECUTED" else "SUCCEEDED")
    assert run.completed_at == now
