"""Crash after the first parallel child is durably recorded, before read_execute returns."""

import asyncio
from copy import deepcopy
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.research_checkpoint import ResearchCheckpoint
from packages.agent_runtime.research_runtime import execute_research_subagents
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.unit.test_research_runtime import RESPONSE, TASK, harness

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_only_completed_sibling_restored_with_its_receipts(db_factory, monkeypatch):
    _, run = await seed_run(db_factory)
    args = {"subtasks": [TASK, {**TASK, "objective": "Review secondary sources"}]}
    graph, initial, send, _ = harness()
    graph.run = run
    graph._checkpoint_active = True
    graph.execution_owner_token = None
    graph.context.workspace_id = str(run.workspace_id)
    graph.service.session_factory = db_factory
    # No budget adapter is required for this synthetic, uncapped Run.
    graph.service.model_attempt_budget_factory = None
    initial["model_round_count"] = 1
    initial["runtime"].pop("max_cost_micro_usd")
    saved = asyncio.Event()
    original = ResearchCheckpoint.save

    async def save(*a, **kw):
        await original(*a, **kw)
        saved.set()

    recovery = False

    async def complete(profile, credential, request):
        if "secondary" in request.messages[-1].content and not recovery:
            await asyncio.Event().wait()
        return RESPONSE

    monkeypatch.setattr(ResearchCheckpoint, "save", save)
    send.side_effect = complete
    first = asyncio.create_task(execute_research_subagents(graph, deepcopy(initial), args))
    await asyncio.wait_for(saved.wait(), 3)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    async with db_factory() as session:
        patch = await session.scalar(
            select(AgentRun.subtask_checkpoints).where(AgentRun.id == run.id)
        )
        assert len(patch["results"]) == 1
    send.reset_mock()
    recovery = True
    restored = deepcopy(initial)
    graph.usage_records = []
    result = await execute_research_subagents(graph, restored, args)
    assert send.await_count == 1
    assert all(item["status"] == "SUCCEEDED" for item in result.data["subagent_results"])
    assert len(restored["research_sessions"]) == 2
    assert sum(r["cost"]["amount"] for r in graph.usage_records) == Decimal("0.04")
    send.reset_mock()
    await execute_research_subagents(graph, restored, args)
    send.assert_not_awaited()
    assert len(restored["usage_records"]) == 2

    swapped = {**args, "subtasks": list(reversed(args["subtasks"]))}
    assert (
        await execute_research_subagents(graph, deepcopy(initial), swapped)
    ).error_code == "UNKNOWN_OUTCOME"
    async with db_factory.begin() as session:
        await session.execute(
            update(AgentRun).where(AgentRun.id == run.id).values(execution_owner=uuid4().hex)
        )
    assert (
        await execute_research_subagents(graph, deepcopy(initial), args)
    ).error_code == "UNKNOWN_OUTCOME"
    send.assert_not_awaited()
