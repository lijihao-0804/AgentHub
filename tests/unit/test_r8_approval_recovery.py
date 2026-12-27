from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.graph import execution_lease
from packages.approvals import service
from packages.approvals.completed_checkpoint import pending_approval_writes_valid
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import bind_action_claim, current_action_claim
from tests.unit.test_r2_expired_approval_recovery import scenario
from tests.unit.test_review_completed_action_recovery import _consumed, _resume
from tests.unit.test_rt06_approval_graph import Round

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("legacy", [True, False])
async def test_pending_writes_follow_three_positional_waits(legacy):
    case = Round()
    await case.start(legacy=legacy)
    for index in range(3):
        head = await case.saver.aget_tuple(case.config)
        assert pending_approval_writes_valid(head)
        task = next(w[0] for w in head.pending_writes if w[1] == "__interrupt__")
        head.pending_writes.append((task, "__error__", RuntimeError()))
        assert pending_approval_writes_valid(head)
        list(case.rows.values())[index].decision_status = "DENIED"
        await case.resume()
    assert not pending_approval_writes_valid(await case.saver.aget_tuple(case.config))


async def test_same_checkpoint_id_rejects_conflicting_writes_and_branches():
    case = Round()
    await case.start()
    head = await case.saver.aget_tuple(case.config)
    assert pending_approval_writes_valid(head)
    (interrupt,) = head.pending_writes
    task = interrupt[0]
    for conflict in (
        interrupt,
        (task, "action_calls", []),
        (task, "branch:to:action_execute", None),
        ("foreign", "__error__", RuntimeError()),
        ("foreign", "__resume__", []),
        (task, "__resume__", [{"approval_id": str(next(iter(case.rows)))}]),
        (task, "__error__"),
    ):
        head.pending_writes.append(conflict)
        assert not pending_approval_writes_valid(head)
        head.pending_writes.pop()
    head.checkpoint["channel_values"]["branch:to:model"] = None
    assert not pending_approval_writes_valid(head)


async def test_partial_wait_rejects_divergent_global_resume():
    case = Round()
    await case.start()
    next(iter(case.rows.values())).decision_status = "APPROVED"
    await case.resume()
    head = await case.saver.aget_tuple(case.config)
    assert pending_approval_writes_valid(head)
    for i, (task, channel, value) in enumerate(head.pending_writes):
        if channel == "__resume__" and isinstance(value, dict):
            head.pending_writes[i] = (task, channel, {**value, "approval_id": str(uuid4())})
    assert not pending_approval_writes_valid(head)


async def test_normal_resume_rechecks_same_id_and_keeps_identity_failure_code():
    case = Round()
    await case.start()
    active = next(iter(case.rows.values()))
    active.decision_status = "APPROVED"
    case.run.thread_id = None
    case.run.waiting_approval_id = active.id
    head = await case.saver.aget_tuple(case.config)

    @asynccontextmanager
    async def saver():
        yield SimpleNamespace(aget_tuple=AsyncMock(return_value=head))

    adapter = LangGraphCheckpointAdapter("unused")
    adapter.checkpointer = saver
    case.service.checkpoint_adapter = adapter
    validate = case.service._validate_resume_checkpoint
    error, pinned = await validate(case.run, active)
    assert not error and not pinned.completed_action
    head.pending_writes.append((head.pending_writes[0][0], "action_calls", []))
    with pytest.raises(AgentHubError) as exc:
        await case.service._approval_resume_payload(case.run, active, head)
    assert exc.value.code == "APPROVAL_RESUME_MISMATCH"
    assert await validate(case.run, active) == ("APPROVAL_CHECKPOINT_INVALID", None)
    case.run.waiting_approval_id = uuid4()
    assert await validate(case.run, active) == ("APPROVAL_RESUME_MISMATCH", None)
    case.service.approval_service.claim_execution.assert_not_awaited()


@pytest.mark.parametrize("fault", [None, "expired", "owner", "args", "no_claim_time"])
async def test_revocation_requires_live_dispatch_authority(monkeypatch, fault):
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=uuid4(),
        agent_version_id=uuid4(),
        status="RUNNING",
        execution_owner="replacement" if fault == "owner" else "original",
        execution_lease_expires_at=now + timedelta(seconds=-1 if fault == "expired" else 60),
    )
    claimed = SimpleNamespace(
        id=uuid4(),
        run_id=run.id,
        agent_version_id=run.agent_version_id,
        claimed_at=None if fault == "no_claim_time" else now,
        execution_attempt_count=1,
        dispatch_started_at=None,
        logical_action_id="key",
        idempotency_key="key",
        tool_identity="write",
        tool_revision_id=uuid4(),
        canonical_arguments={},
        canonical_args_hash=canonical_json_hash({}),
        execution_status="CLAIMED",
    )
    row = SimpleNamespace(**vars(claimed))
    if fault == "args":
        row.canonical_arguments = {"other": True}
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = row
    session.execute.return_value = SimpleNamespace(scalar_one=lambda: now)
    monkeypatch.setattr(service, "_lock_action_run", AsyncMock(return_value=run))
    allowed = await service.ApprovalService(lambda: session).authorize_dispatch(
        SimpleNamespace(workspace_id=str(uuid4())),
        claimed,
        run_id=run.id,
        owner="original",
        consume=False,
        access_revoked=True,
    )
    assert not allowed and row.dispatch_started_at is None
    if fault:
        assert row.execution_status == "CLAIMED"
        session.commit.assert_not_awaited()
    else:
        assert (row.execution_status, row.failure_code) == ("FAILED", "ACTION_NOT_DISPATCHED")
        session.commit.assert_awaited_once()


@pytest.mark.parametrize("owner", ["new", None, "old"])
async def test_stale_graph_cannot_claim_recovered_wait(monkeypatch, owner):
    run = SimpleNamespace(
        id=uuid4(),
        execution_owner=owner,
        status="RUNNING" if owner else "WAITING_APPROVAL",
        execution_lease_expires_at=datetime.now(UTC)
        + timedelta(seconds=-1 if owner == "old" else 60),
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = None
    monkeypatch.setattr(service, "_lock_action_run", AsyncMock(return_value=run))
    ctx = SimpleNamespace(workspace_id=str(uuid4()))
    with bind_action_claim(run.id, "old", "logical"):
        assert await service.ApprovalService(lambda: session).claim_execution(ctx, uuid4()) is None
    assert current_action_claim() is None
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("fault", ["foreign_resume", "consumed"])
async def test_wait_requires_pending_policy_without_foreign_resume(monkeypatch, fault):
    case, worker, _, _ = await scenario(monkeypatch)
    head = await case.saver.aget_tuple(case.config)
    if fault == "foreign_resume":
        head.pending_writes.append((str(uuid4()), "__resume__", [{"approval_id": str(uuid4())}]))
    else:
        key = "branch:to:policy"
        head.checkpoint["versions_seen"]["policy"] = {key: head.checkpoint["channel_versions"][key]}
    case.saver.aget_tuple = AsyncMock(return_value=head)
    run, _, _ = await worker._recover(case.run.workspace_id, case.run.id)
    assert run.status == "NEEDS_ATTENTION" and run.failure_code == "APPROVAL_CHECKPOINT_INVALID"


async def test_resume_rejects_action_older_than_consumed_version(monkeypatch):
    case = await _consumed(monkeypatch)
    key = "branch:to:action_execute"
    case.head.checkpoint["versions_seen"]["action_execute"] = {
        key: "99999999999999999999999999999999"
    }
    case.saver.aget_tuple = AsyncMock(return_value=case.head)
    with pytest.raises(AgentHubError) as exc:
        await _resume(case)
    assert exc.value.code == "APPROVAL_CHECKPOINT_INVALID"
    case.graph.invoke.assert_not_awaited()
    case.service.action_runtime.execute.assert_not_awaited()


@pytest.mark.parametrize("beat", [True, False])
@pytest.mark.parametrize("outcome", ["NOT_STARTED", "CLAIMED", "CONFIRMED_NOT_EXECUTED"])
async def test_crash_before_run_commit(monkeypatch, beat, outcome):
    case, worker, rows, _ = await scenario(monkeypatch)
    run, row = case.run, rows[0]
    run.waiting_approval_id = row.id
    for sibling in rows[1:]:
        sibling.decision_status = "CANCELLED"
    row.decision_status = "APPROVED"
    row.execution_status = outcome
    if outcome != "CONFIRMED_NOT_EXECUTED":
        run.status = "CANCEL_REQUESTED"
    if outcome != "NOT_STARTED":
        row.execution_attempt_count = 1
        row.claimed_at = datetime.now(UTC)
    session = AsyncMock()
    session.scalar.return_value = None  # No unresolved budget attempt.
    session.scalars.return_value = rows
    if beat:
        await worker._recover(run.workspace_id, run.id)
    else:
        monkeypatch.setattr(execution_lease, "append_run_terminal_event", AsyncMock())
        await execution_lease._mark_interrupted(session, run, "RUN_EXECUTION_LEASE_EXPIRED")
        run.execution_owner = None
    if outcome == "NOT_STARTED":
        assert run.status == "CANCELLED" and run.waiting_approval_id is None
        assert row.execution_status == "NOT_STARTED"
    else:
        assert run.status == "NEEDS_ATTENTION"
        assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
        if outcome == "CLAIMED":
            assert row.execution_status == "UNKNOWN_OUTCOME"
        else:
            assert await service._close_reconciled_run(session, run, datetime.now(UTC))
            assert run.status == "FAILED" and run.failure_code == outcome
