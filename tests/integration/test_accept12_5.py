import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunExecutionOverrides, AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle
from packages.evaluation.thread_adapter import ThreadProtection
from packages.threads.models import ThreadTurn
from packages.threads.service import ThreadService
from tests.integration.test_case_budget_ledger import (
    TEST_DATABASE_URL,
    _create_budget_case,
    migrated_database,  # noqa: F401
)
from tests.integration.test_case_budget_ledger import (
    db_resources as db_resources,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Requires isolated PostgreSQL"),
]


async def test_reserved_executor_and_attach_are_checked_before_commit(db_resources, monkeypatch):
    _, factory = db_resources
    fixture = await _create_budget_case(factory, monkeypatch, turn_count=1)
    owned = fixture.owned
    ctx = owned.context
    first = fixture.turns[0]
    text = "synthetic second question"
    reservation = await InteractiveLifecycle(factory).reserve_turn(
        owned.identity, turn_index=1, input_hash=hashlib.sha256(text.encode()).hexdigest()
    )
    threads = ThreadService(factory, thread_protection=ThreadProtection())
    turn = await threads.open_turn(
        ctx, first.thread.id, user_input=text, client_token=reservation.client_token
    )
    runtime = AgentRunService(factory, **run_policies())
    overrides = AgentRunExecutionOverrides.for_evaluation(
        owned.variant.effective_knowledge_snapshots,
        wiki_publications=owned.variant.effective_wiki_publications,
    )
    principal = ctx.organization.principal.model_copy(update={"user_id": str(uuid4())})
    other = ctx.model_copy(
        update={"organization": ctx.organization.model_copy(update={"principal": principal})}
    )
    for actor, target, options in (
        (ctx, first.turn, overrides),
        (other, turn, overrides),
        (ctx, turn, None),
    ):
        with pytest.raises(AgentHubError) as err:
            await runtime.prepare_run(
                actor,
                agent_version_id=owned.variant.agent_version_id,
                thread_id=first.thread.id,
                thread_turn_id=target.id,
                input_text=target.user_input,
                execution_overrides=options,
            )
        assert err.value.code == "INTERACTIVE_CASE_EXECUTOR_REQUIRED"
    with pytest.raises(AgentHubError):
        await threads.attach_run(ctx, turn_id=turn.id, run_id=first.run.id)
    async with factory() as session:
        assert (
            await session.scalar(select(AgentRun.id).where(AgentRun.thread_turn_id == turn.id))
            is None
        )
        assert (await session.get(ThreadTurn, turn.id)).agent_run_id is None
    run = await runtime.prepare_run(
        ctx,
        agent_version_id=owned.variant.agent_version_id,
        thread_id=first.thread.id,
        thread_turn_id=turn.id,
        input_text=text,
        execution_overrides=overrides,
    )
    assert run.is_evaluation
    await threads.attach_run(ctx, turn_id=turn.id, run_id=run.id)
    with pytest.raises(AgentHubError):
        await threads.attach_run(ctx, turn_id=turn.id, run_id=first.run.id)
    async with factory() as session:
        assert (await session.get(ThreadTurn, turn.id)).agent_run_id == run.id
