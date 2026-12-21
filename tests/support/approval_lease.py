"""Short-lived ownership for synthetic approval proposals in isolated PostgreSQL."""

from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import undefer

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_transitions import resume_wait


@asynccontextmanager
async def approval_lease(factory, run_id, *, resume_approval_id=None):
    """Commit ownership before the service opens its independent transaction."""
    token = uuid4().hex
    async with factory() as session:
        run = await session.get(
            AgentRun, run_id, with_for_update=True, options=[undefer(AgentRun.subtask_checkpoints)]
        )
        assert run.execution_owner is None and run.execution_lease_expires_at is None
        now = await session.scalar(select(func.clock_timestamp()))
        run.execution_owner = token
        run.execution_lease_expires_at = now + timedelta(minutes=1)
        if resume_approval_id is not None:
            assert run.resume_pending
            resumed = resume_wait(run, token, resume_approval_id, now)
            assert resumed
            run.resume_pending = False
        assert run.status == "RUNNING"
        await session.commit()
    try:
        yield token
    finally:
        async with factory() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            assert run.execution_owner == token
            run.execution_owner = run.execution_lease_expires_at = None
            await session.commit()
