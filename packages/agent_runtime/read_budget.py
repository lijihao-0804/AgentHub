"""Run-scoped admission for parent and research tool reads."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from sqlalchemy import func, update

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_config import DEFAULT_RUNTIME_LIMITS
from packages.tools.contracts import ToolResult


class RunReadBudget:
    """One semaphore per executing graph. The Run row survives graph restarts."""

    def __init__(self, runtime):
        limits = {**DEFAULT_RUNTIME_LIMITS, **runtime}
        self.limit = limits["max_tool_calls"]
        self.slots = asyncio.Semaphore(limits["max_parallel_reads"])
        self.used = 0
        # Shared by parent and delegated reads, even with separate state copies.
        self.binding_failure: str | None = None

    async def _reserve(self, graph) -> bool:
        if self.used >= self.limit:
            return False
        run = graph.run
        owner = getattr(graph, "execution_owner_token", None)
        if owner is None and not isinstance(run, AgentRun):
            # Standalone graphs have only their in-memory checkpoint.
            self.used += 1
            return True
        # A stale graph checkpoint can only raise the floor. Commit before
        # entering a handler, even when the graph has no checkpoint backend.
        used = func.greatest(AgentRun.physical_read_count, self.used)
        statement = (
            update(AgentRun)
            .where(
                AgentRun.workspace_id == run.workspace_id,
                AgentRun.id == run.id,
                AgentRun.status == "RUNNING",
                AgentRun.execution_owner == owner,
                AgentRun.execution_lease_expires_at > func.clock_timestamp()
                if owner is not None
                else AgentRun.execution_lease_expires_at.is_(None),
                used < self.limit,
            )
            .values(physical_read_count=used + 1)
            .returning(AgentRun.physical_read_count)
        )
        async with graph.service.session_factory() as session:
            count = await session.scalar(statement)
            if count is None:
                return False
            await session.commit()
        # Siblings may finish awaiting commit in a different order.
        self.used = max(self.used, count)
        return True

    @asynccontextmanager
    async def admit(self, graph, state):
        async with self.slots:
            if await graph._stop_if_requested() is not None:
                yield ToolResult.failure("RUN_CANCELLED", "The run stopped before the read.")
            elif self.binding_failure:
                yield ToolResult.failure(self.binding_failure, "Evaluation binding rejected.")
            elif not await self._reserve(graph):
                yield ToolResult.failure(
                    "AGENT_MAX_TOOL_CALLS_EXCEEDED", "No Run read allowance is available."
                )
            else:
                state["physical_read_count"] = self.used
                yield None


def read_budget(graph, state) -> RunReadBudget:
    # No await between lookup and installation. Sibling Workers share the
    # same permits even when they receive distinct copies of the state.
    budget = getattr(graph, "_read_budget", None)
    if budget is None:
        budget = graph._read_budget = RunReadBudget(state.get("runtime", {}))
    budget.used = max(
        budget.used,
        state.get("physical_read_count", 0),
        getattr(graph.run, "physical_read_count", 0) or 0,
    )
    return budget
