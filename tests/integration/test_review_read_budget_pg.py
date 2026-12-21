"""A process-local checkpoint cannot restore spent physical reads on takeover."""

import asyncio

import pytest

from apps.run_policies import run_policies
from packages.agent_runtime.graph.execution_lease import run_execution_lease
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.read_budget import read_budget
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_service import AgentRunService
from tests.integration.test_m4d_streaming_budget import (
    TEST_DATABASE_URL,
    _seed,
    db_factory,  # noqa: F401
    migrated_database,  # noqa: F401
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_lost_checkpoint_and_late_owner_cannot_reset_read_limit(db_factory):  # noqa: F811
    base = await _seed(db_factory)
    ctx = base["context"]
    ctx = ctx.model_copy(update={"permissions": ctx.permissions | {"workspace_read"}})
    service = AgentRunService(db_factory, **run_policies())
    run = await service.prepare_run(ctx, agent_version_id=base["version"].id, input_text="q")
    spent = []

    def lease():
        return run_execution_lease(
            db_factory, run.workspace_id, run.id, allowed_statuses={"RUNNING"}
        )

    async def read(owner):
        # New graph, original detached Run and no post-dispatch checkpoint.
        graph = _AgentRunGraph(service, ctx, run, execution_owner_token=owner)
        state = {"runtime": {"max_tool_calls": 3, "max_parallel_reads": 2}}
        async with read_budget(graph, state).admit(graph, state) as denied:
            if denied is not None:
                return False
            spent.append(state["physical_read_count"])
            return True

    async def transition(status):
        async with db_factory.begin() as session:
            persisted = await session.get(AgentRun, run.id, with_for_update=True)
            persisted.status = status

    async with lease() as first:
        assert first and await read(first)
        # Simulate the durable pause and subsequent resumption without
        # seeding any remaining allowance from the new application process.
        await transition("WAITING_APPROVAL")
    await transition("RUNNING")
    async with lease() as second:
        assert second and second != first
        assert not await read(first)
        # Three independent state copies compete for two remaining slots.
        assert sum(await asyncio.gather(*(read(second) for _ in range(3)))) == 2
        await transition("WAITING_APPROVAL")
    await transition("RUNNING")
    async with lease() as third:
        assert third and not await read(third)
    assert sorted(spent) == [1, 2, 3]
    stored = await service.get_run(ctx, run.id)
    assert stored.physical_read_count == 3 and stored.tool_call_count == 0
