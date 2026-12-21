"""Database-free checks of interactive Run writes and transaction ownership."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.interactive_transitions import InteractiveRunTransitions
from packages.agent_runtime.models import AgentRun
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle

pytestmark = pytest.mark.asyncio


def _run(workspace_id, **values):
    return AgentRun(id=uuid4(), workspace_id=workspace_id, **{"status": "RUNNING", **values})


def _sql(call):
    return call.args[0].compile(dialect=postgresql.dialect())


async def test_live_owner_and_wrong_workspace_cannot_be_overwritten():
    session = AsyncMock(spec=AsyncSession)
    operations = InteractiveRunTransitions()
    now = datetime.now(UTC)
    run = _run(uuid4(), execution_owner="active", execution_lease_expires_at=now + timedelta(1))
    for operation, status in (
        (operations.fence_expired, "RUNNING"),
        (operations.mark_unknown, "SUCCEEDED"),
    ):
        run.status = status
        assert not await operation(session, workspace_id=run.workspace_id, run=run, now=now)
        run.execution_lease_expires_at = now
        assert not await operation(session, workspace_id=uuid4(), run=run, now=now)
        run.execution_lease_expires_at = now + timedelta(1)
    session.scalar.assert_not_awaited()


async def test_expired_owner_compare_and_set_rejects_replacement():
    session = AsyncMock(spec=AsyncSession)
    now = datetime.now(UTC)
    run = _run(uuid4(), execution_owner="old", execution_lease_expires_at=now)
    session.scalar.return_value = None
    assert not await InteractiveRunTransitions().fence_expired(
        session, workspace_id=run.workspace_id, run=run, now=now
    )
    sql = _sql(session.scalar.await_args)
    where = str(sql).split(" WHERE ")[1]
    for field in ("workspace_id", "id", "status", "execution_owner", "execution_lease_expires_at"):
        assert f"agent_runs.{field} =" in where
    assert "old" in sql.params.values()
    assert sql.params["status"] == "NEEDS_ATTENTION"
    assert sql.params["execution_owner"] is None
    session.commit.assert_not_awaited()
    session.rollback.assert_not_awaited()


@pytest.mark.parametrize("reason", [None, "ACTION_OUTCOME_UNKNOWN"])
async def test_unknown_outcome_keeps_prior_failure(reason):
    session = AsyncMock(spec=AsyncSession)
    run = _run(uuid4(), status="SUCCEEDED", failure_code=reason)
    updated = AgentRun(
        id=run.id,
        workspace_id=run.workspace_id,
        status="NEEDS_ATTENTION",
        failure_code=reason or "INTERACTIVE_UNKNOWN_OUTCOME",
    )
    session.scalar.side_effect = [updated, None]
    assert await InteractiveRunTransitions().mark_unknown(
        session, workspace_id=run.workspace_id, run=run, now=datetime.now(UTC)
    )
    sql = _sql(session.scalar.await_args_list[0])
    assert sql.params["status"] == "NEEDS_ATTENTION"
    assert sql.params["failure_code"] == (reason or "INTERACTIVE_UNKNOWN_OUTCOME")
    assert "agent_runs.execution_owner IS NULL" in str(sql)
    session.commit.assert_not_awaited()


async def test_batch_excludes_unknown_and_live_runs_and_leaves_rollback_to_caller():
    session = AsyncMock(spec=AsyncSession)
    workspace = uuid4()
    episode = SimpleNamespace(workspace_id=workspace, thread_id=uuid4())
    safe, raced, unknown = (_run(workspace) for _ in range(3))
    live = _run(
        workspace,
        execution_owner="live",
        execution_lease_expires_at=datetime.now(UTC) + timedelta(1),
    )
    updated = AgentRun(id=safe.id, workspace_id=workspace, status="CANCELLED")
    session.scalars.side_effect = [[safe, raced, unknown, live], [updated]]
    # Approval, pending step and budget evidence per ownerless Run.
    session.scalar.side_effect = [0, 0, None, 0, 0, None, 1, 0, None]
    session.execute.side_effect = RuntimeError("approval write failed")
    lifecycle = InteractiveLifecycle(AsyncMock(), run_transitions=InteractiveRunTransitions())
    with pytest.raises(RuntimeError, match="approval write failed"):
        await lifecycle._stabilize_preparation_runs(session, episode=episode, turns=[])
    session.add.assert_called_once()
    assert session.add.call_args.args[0].agent_run_id == safe.id
    assert session.scalars.await_count == 2
    sql = _sql(session.scalars.await_args)
    assert "agent_runs.execution_owner IS NULL" in str(sql)
    assert "agent_runs.workspace_id =" in str(sql)
    assert set(sql.params["status_1"]) == {"RUNNING", "CANCEL_REQUESTED", "WAITING_APPROVAL"}
    assert set(sql.params["id_1"]) == {safe.id, raced.id}
    assert _sql(session.execute.await_args).params["run_id_1"] == [safe.id]
    session.commit.assert_not_awaited()
    session.rollback.assert_not_awaited()
    await session.rollback()
    session.rollback.assert_awaited_once()
