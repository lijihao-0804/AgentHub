"""Coach binding contract, without a database or a running API."""

from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.threads.coach_binding import CoachBindings
from packages.threads.coach_models import CoachBinding

pytestmark = pytest.mark.asyncio


@pytest.fixture
def context():
    return WorkspaceExecutionContext.model_validate(
        {
            "organization": {
                "principal": {"request_id": "r", "trace_id": "t", "user_id": str(uuid4())},
                "organization_id": str(uuid4()),
                "org_role": "MEMBER",
            },
            "workspace_id": str(uuid4()),
            "workspace_role": "DEVELOPER",
            "permissions": ["agent_run"],
        }
    )


@pytest.fixture
def keys():
    return {"agent_id": uuid4(), "subject_id": uuid4(), "conversation_id": uuid4()}


@pytest.fixture
def session(context, keys):
    db = MagicMock(spec=AsyncSession)
    db.scalar.return_value = None
    db.get.return_value = CoachBinding(
        workspace_id=UUID(context.workspace_id),
        actor_id=UUID(context.user_id),
        thread_id=uuid4(),
        **keys,
    )
    return db


@pytest.fixture
def factory(session):
    factory = MagicMock()
    factory.begin.return_value.__aenter__.return_value = session
    factory.return_value.__aenter__.return_value = session
    return factory


def assert_hidden(error):
    assert (error.status_code, error.code, error.message) == (
        404,
        "THREAD_NOT_FOUND",
        "The thread was not found.",
    )


async def test_reserve_atomic_insert_and_retry(factory, session, context, keys):
    def inserted(statement):
        compiled = statement.compile(dialect=postgresql.dialect())
        assert "ON CONFLICT (workspace_id, conversation_id) DO NOTHING" in str(compiled)
        assert "RETURNING coach_bindings.thread_id" in str(compiled)
        params = compiled.params
        assert params["workspace_id"] == UUID(context.workspace_id)
        assert params["actor_id"] == UUID(context.user_id)
        assert all(params[k] == v for k, v in keys.items())
        assert params["thread_id"].version == 4
        return params["thread_id"]

    session.scalar.side_effect = inserted
    winner = await CoachBindings(factory).reserve(context, **keys)
    session.get.assert_not_awaited()
    factory.begin.return_value.__aexit__.assert_awaited_once_with(None, None, None)

    session.scalar.side_effect = None
    session.get.return_value.thread_id = winner
    assert await CoachBindings(factory).reserve(context, **keys) == winner
    session.get.assert_awaited_once_with(
        CoachBinding,
        {"workspace_id": UUID(context.workspace_id), "conversation_id": keys["conversation_id"]},
        with_for_update=False,
    )


async def test_require_reads_only_and_scopes_workspace(factory, session, context, keys):
    bindings = CoachBindings(factory)
    row = session.get.return_value
    assert await bindings.require(context, **keys) == row.thread_id
    assert row.revoked_at is None
    other = uuid4()
    session.get.return_value = None
    with pytest.raises(AgentHubError) as exc:
        await bindings.require(context.model_copy(update={"workspace_id": str(other)}), **keys)
    assert_hidden(exc.value)
    session.get.assert_awaited_with(
        CoachBinding,
        {"workspace_id": other, "conversation_id": keys["conversation_id"]},
        with_for_update=False,
    )
    factory.begin.assert_not_called()
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize("operation", ["reserve", "require", "revoke"])
@pytest.mark.parametrize("mismatch", ["subject_id", "actor_id", "agent_id", "missing"])
async def test_no_existence_oracle(factory, session, context, keys, operation, mismatch):
    row = session.get.return_value
    if mismatch == "missing":
        session.get.return_value = None
    else:
        setattr(row, mismatch, uuid4())
    with pytest.raises(AgentHubError) as exc:
        await getattr(CoachBindings(factory), operation)(context, **keys)
    assert_hidden(exc.value)
    assert row.revoked_at is None


async def test_revoke_preserves_tombstone(factory, session, context, keys):
    bindings = CoachBindings(factory)
    row = session.get.return_value
    assert await bindings.revoke(context, **keys) == row.thread_id
    assert session.get.await_args.kwargs["with_for_update"] is True
    stamp = row.revoked_at
    assert stamp is not None
    assert await bindings.revoke(context, **keys) == row.thread_id
    assert row.revoked_at == stamp
    for operation in (bindings.require, bindings.reserve):
        with pytest.raises(AgentHubError) as exc:
            await operation(context, **keys)
        assert_hidden(exc.value)
    assert row.revoked_at == stamp


@pytest.mark.parametrize(
    "change",
    [
        {"workspace_id": str(UUID(int=0))},
        {"user_id": str(UUID(int=0))},
        {"workspace_id": "invalid"},
        {"workspace_role": "VIEWER"},
        {"workspace_role": None},
        {"permissions": []},
        {"user_id": None},
        {"user_id": "invalid"},
    ],
)
async def test_reject_invalid_service_context_before_io(factory, context, keys, change):
    data = context.model_dump()
    if "user_id" in change:
        data["organization"]["principal"].update(change)
    else:
        data.update(change)
    invalid = WorkspaceExecutionContext.model_validate(data)
    bindings = CoachBindings(factory)
    for operation in (bindings.reserve, bindings.require, bindings.revoke):
        with pytest.raises(AgentHubError) as exc:
            await operation(invalid, **keys)
        assert_hidden(exc.value)
    factory.assert_not_called()
    factory.begin.assert_not_called()
