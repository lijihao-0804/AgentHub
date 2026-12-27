import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunExecutionOverrides, AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.threads.service import ThreadService

pytestmark = pytest.mark.asyncio


@pytest.fixture
def entry():
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    ctx = SimpleNamespace(
        workspace_id=str(uuid4()), user_id=str(uuid4()), permissions={"agent_run", "evaluation_run"}
    )
    turn = SimpleNamespace(
        id=uuid4(),
        thread_id=uuid4(),
        user_input="question",
        input_hash=hashlib.sha256(b"question").hexdigest(),
        agent_run_id=None,
        agent_version_id=uuid4(),
        legacy_recovery_required=False,
        client_token="reserved",
    )
    run = SimpleNamespace(
        id=uuid4(),
        thread_id=turn.thread_id,
        thread_turn_id=turn.id,
        input_text=turn.user_input,
        agent_version_id=turn.agent_version_id,
    )
    return session, ctx, turn, run


@pytest.mark.parametrize(
    "field",
    [
        "overwrite",
        "thread_id",
        "thread_turn_id",
        "input_text",
        "agent_version_id",
        "legacy",
        "missing",
    ],
)
async def test_attach_rejects_conflicts(entry, field):
    session, ctx, turn, run = entry
    if field == "overwrite":
        turn.agent_run_id = uuid4()
    elif field == "legacy":
        turn.legacy_recovery_required = True
    elif field != "missing":
        setattr(run, field, uuid4())
    original = turn.agent_run_id
    session.scalar.side_effect = [
        SimpleNamespace(id=turn.thread_id),
        turn,
        None if field == "missing" else run,
    ]
    with pytest.raises(AgentHubError) as err:
        await ThreadService(lambda: session).attach_run(ctx, turn_id=turn.id, run_id=run.id)
    assert err.value.status_code == 409
    assert turn.agent_run_id == original
    session.commit.assert_not_awaited()


async def test_valid_attach_then_replay(entry):
    session, ctx, turn, run = entry
    thread = SimpleNamespace(id=turn.thread_id)
    session.scalar.side_effect = [thread, turn, run, thread, turn, run]
    service = ThreadService(lambda: session)
    for _ in range(2):
        await service.attach_run(ctx, turn_id=turn.id, run_id=run.id)
    assert turn.agent_run_id == run.id
    assert "FOR UPDATE" in str(session.scalar.await_args_list[0].args[0])
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("mode", ["bare", "permission", "reservation", "ordinary", "case", "api"])
async def test_direct_creation_checks_before_replay(entry, mode):
    session, ctx, turn, run = entry
    if mode == "permission":
        ctx.permissions.remove("evaluation_run")
    turn.agent_run_id = run.id
    session.scalar.side_effect = [
        turn,
        None if mode == "ordinary" else uuid4(),
        run if mode == "ordinary" else None,
    ]
    runtime = AgentRunService(lambda: session, **({} if mode == "bare" else run_policies()))
    budget = SimpleNamespace(case_id=uuid4(), turn_index=2) if mode == "case" else None
    options = AgentRunExecutionOverrides.for_evaluation([], case_budget=budget)
    request = runtime.prepare_run(
        ctx,
        agent_version_id=run.agent_version_id,
        thread_id=turn.thread_id,
        thread_turn_id=turn.id,
        input_text=turn.user_input,
        execution_overrides=None if mode == "api" else options,
    )
    if mode == "ordinary":
        assert await request is run
    else:
        with pytest.raises(AgentHubError) as err:
            await request
        assert err.value.code == (
            "THREAD_PROTECTION_UNAVAILABLE"
            if mode == "bare"
            else "INTERACTIVE_CASE_EXECUTOR_REQUIRED"
        )
    if mode == "reservation":
        sql = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
        assert "FOR SHARE OF" in str(sql)
        assert {"reserved", "RESERVED", run.agent_version_id} <= {
            v for v in sql.params.values() if not isinstance(v, list)
        }
        assert "created_by" in str(sql) and "input_hash" in str(sql)
    if mode in {"permission", "api", "case"}:
        assert session.scalar.await_count == 2
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("mode", ["valid", "hash", "owner"])
async def test_reserved_replay_matches_input_and_run_owner(entry, mode):
    session, ctx, turn, run = entry
    turn.agent_run_id = run.id
    if mode == "hash":
        turn.input_hash = "0" * 64
    run.created_by = uuid4() if mode == "owner" else UUID(ctx.user_id)
    case = uuid4()
    session.scalar.side_effect = [turn, case, case, run]
    request = AgentRunService(lambda: session, **run_policies()).prepare_run(
        ctx,
        agent_version_id=run.agent_version_id,
        thread_id=turn.thread_id,
        thread_turn_id=turn.id,
        input_text=turn.user_input,
        execution_overrides=AgentRunExecutionOverrides.for_evaluation([]),
    )
    if mode == "valid":
        assert await request is run
    else:
        with pytest.raises(AgentHubError) as err:
            await request
        assert err.value.code == "THREAD_TURN_BINDING_INVALID"
    session.commit.assert_not_awaited()
