"""Direct callers must satisfy the same thread safeguards as API callers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scenario_driver import ScriptedScenarioDriver
from packages.evaluation.thread_adapter import ThreadProtection
from packages.threads.protection import ThreadProtectionPort
from packages.threads.service import ThreadService


@pytest.fixture
def entry():
    session = MagicMock(spec=AsyncSession)
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    runtime = SimpleNamespace(
        session_factory=factory, prepare_run=AsyncMock(), prepare_stream=AsyncMock()
    )
    context = SimpleNamespace(
        workspace_id=str(uuid4()), permissions={"agent_run"}, execution_origin="EVALUATION"
    )
    thread = SimpleNamespace(id=uuid4(), kind="support", agent_id=uuid4())
    return session, runtime, context, thread


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "resolve", "submit", "stream"])
@pytest.mark.parametrize("configured", [False, True])
async def test_direct_operations_fail_closed_before_mutation(entry, operation, configured):
    session, runtime, context, thread = entry
    session.scalar.side_effect = [thread, uuid4()]
    service = ThreadService(
        runtime.session_factory,
        run_service=runtime,
        thread_protection=ThreadProtection() if configured else None,
    )
    with pytest.raises(AgentHubError) as rejected:
        if operation == "delete":
            await service.delete_thread(context, thread.id)
        elif operation == "resolve":
            await service.resolve_agent_version(context, thread.id)
        elif operation == "submit":
            await service.submit_turn(context, thread.id, user_input="hello")
        else:
            await service.ensure_stream_run(
                context,
                thread_id=thread.id,
                agent_version_id=uuid4(),
                turn=SimpleNamespace(id=uuid4(), thread_id=thread.id),
            )

    if configured:
        assert rejected.value.code == (
            "EVALUATION_EVIDENCE_RETAINED"
            if operation == "delete"
            else "INTERACTIVE_CASE_EXECUTOR_REQUIRED"
        )
        query = session.scalar.await_args.args[0].compile()
        assert set(query.params.values()) == {UUID(context.workspace_id), thread.id}
        assert "reserved_thread_id" in str(query)
        assert ("case_budget_accounts" in str(query)) == (operation != "delete")
    else:
        assert rejected.value.code == "THREAD_PROTECTION_UNAVAILABLE"
        assert rejected.value.status_code == 503
    session.delete.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()
    session.rollback.assert_not_awaited()
    runtime.prepare_run.assert_not_awaited()
    runtime.prepare_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_thread_label_cannot_bypass_executor_check(entry):
    session, runtime, context, thread = entry
    thread.kind = "general"
    session.scalar.side_effect = [thread, uuid4()]
    service = ThreadService(runtime.session_factory, thread_protection=ThreadProtection())
    with pytest.raises(AgentHubError) as rejected:
        await service.resolve_agent_version(context, thread.id)
    assert rejected.value.code == "INTERACTIVE_CASE_EXECUTOR_REQUIRED"


@pytest.mark.asyncio
async def test_delete_checks_locked_thread_in_same_transaction(entry):
    session, runtime, context, thread = entry
    protection = AsyncMock(spec=ThreadProtectionPort)
    session.scalar.side_effect = [thread, None, None, None, None]
    service = ThreadService(runtime.session_factory, thread_protection=protection)
    await service.delete_thread(context, thread.id)
    assert "FOR UPDATE" in str(session.scalar.await_args_list[0].args[0])
    protection.require_deletable.assert_awaited_once_with(
        session, workspace_id=UUID(context.workspace_id), thread_id=thread.id
    )
    session.delete.assert_awaited_once_with(thread)
    session.commit.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_scenario_wires_independent_protection_and_allows_uncapped_version(entry):
    session, runtime, context, thread = entry
    driver = ScriptedScenarioDriver(runtime, driver_kind="runtime")
    assert isinstance(driver.threads.thread_protection, ThreadProtection)
    assert driver.threads.run_service is runtime
    version = uuid4()
    session.scalar.side_effect = [thread, None, version]
    assert await driver.threads.resolve_agent_version(context, thread.id) == (thread, version)
    session.commit.assert_not_awaited()
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_evaluation_origin_does_not_grant_submission(entry):
    session, runtime, context, thread = entry
    context.permissions = set()
    service = ThreadService(
        runtime.session_factory, run_service=runtime, thread_protection=ThreadProtection()
    )
    with pytest.raises(AgentHubError) as rejected:
        await service.ensure_stream_run(
            context, thread_id=thread.id, agent_version_id=uuid4(), turn=SimpleNamespace()
        )
    assert rejected.value.code == "FORBIDDEN"
    session.scalar.assert_not_awaited()
    runtime.prepare_stream.assert_not_awaited()
