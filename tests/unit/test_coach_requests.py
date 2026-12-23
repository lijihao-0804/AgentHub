"""Offline checks for Coach request identity, replay and migration SQL."""

from importlib import import_module
from io import StringIO
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateTable

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.threads.coach_requests import CoachRequest, reserve_request
from packages.threads.models import AgentThread

migration = import_module("migrations.versions.0103_coach_requests")


@pytest.fixture
def reservation():
    context = MagicMock(spec=WorkspaceExecutionContext, workspace_id=str(uuid4()))
    session = MagicMock(spec=AsyncSession)
    factory = MagicMock()
    factory.begin.return_value.__aenter__.return_value = session
    values = dict(thread_id=uuid4(), client_token=uuid4().hex, digest="a" * 64)
    session.execute.return_value = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = values["thread_id"]
    return factory, session, context, values


@pytest.mark.asyncio
async def test_insert_only_scoped_key_and_digest(reservation):
    factory, session, context, values = reservation
    session.scalar.return_value = values["digest"]
    await reserve_request(factory, context, **values)
    session.scalar.assert_awaited_once()
    sql = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert sql.params == {"workspace_id": UUID(context.workspace_id), **values}
    assert "ON CONFLICT (workspace_id, thread_id, client_token) DO NOTHING" in str(sql)
    assert "RETURNING coach_requests.digest" in str(sql)
    factory.begin.return_value.__aexit__.assert_awaited_once_with(None, None, None)


@pytest.mark.asyncio
async def test_revoked_thread_hides_even_digest_conflicts(reservation):
    factory, session, context, values = reservation
    session.scalar.return_value = None
    session.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(AgentHubError) as error:
        await reserve_request(factory, context, **values)
    assert error.value.status_code == 404
    assert error.value.code == "THREAD_NOT_FOUND"
    session.scalar.assert_awaited_once()
    session.execute.return_value.scalar_one_or_none.assert_called_once_with()


@pytest.mark.asyncio
async def test_same_digest_replay_checks_whole_key(reservation):
    factory, session, context, values = reservation
    session.scalar.side_effect = [None, values["digest"]]
    await reserve_request(factory, context, **values)
    assert session.scalar.await_count == 2
    sql = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    assert str(sql).startswith("SELECT coach_requests.digest")
    assert sql.params == {
        "workspace_id_1": UUID(context.workspace_id),
        "thread_id_1": values["thread_id"],
        "client_token_1": values["client_token"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["b" * 64, None])
async def test_different_or_missing_digest_fails_closed(reservation, stored):
    factory, session, context, values = reservation
    session.scalar.side_effect = [None, stored]
    with pytest.raises(AgentHubError) as error:
        await reserve_request(factory, context, **values)
    assert error.value.status_code == 409
    assert error.value.code == "THREAD_TURN_IDEMPOTENCY_CONFLICT"
    assert values["digest"] not in error.value.message
    assert factory.begin.return_value.__aexit__.await_args.args[0] is AgentHubError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("client_token", "A" * 32),
        ("client_token", "a" * 31),
        ("client_token", "a" * 33),
        ("digest", "g" * 64),
        ("digest", "a" * 63),
        ("digest", "a" * 64 + "\n"),
    ],
)
async def test_invalid_request_never_reaches_database(reservation, field, bad):
    factory, _, context, values = reservation
    values[field] = bad
    with pytest.raises(AgentHubError) as error:
        await reserve_request(factory, context, **values)
    assert error.value.status_code == 422
    factory.begin.assert_not_called()


def _sql(step):
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        step()
    return " ".join(output.getvalue().split())


def test_migration_matches_digest_only_schema():
    assert migration.revision == "0103_coach_requests"
    assert migration.down_revision == "0102_coach_bindings"
    table = CoachRequest.__table__
    assert list(table.c.keys()) == ["workspace_id", "thread_id", "client_token", "digest"]
    assert list(table.primary_key.columns.keys()) == ["workspace_id", "thread_id", "client_token"]
    assert all(not column.nullable for column in table.c)
    (fk,) = table.foreign_key_constraints
    assert fk.referred_table is AgentThread.__table__
    assert fk.ondelete == "CASCADE"
    sql = _sql(migration.upgrade)
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    assert " ".join(ddl.split()) in sql
    assert "FOREIGN KEY(workspace_id, thread_id) REFERENCES agent_threads (workspace_id, id)" in sql
    assert "CHECK (client_token ~ '^[0-9a-f]{32}$')" in sql
    assert "CHECK (digest ~ '^[0-9a-f]{64}$')" in sql
    assert _sql(migration.downgrade) == "DROP TABLE coach_requests;"


def test_rls_inherits_coach_binding_enforcement():
    sql = _sql(migration.upgrade)
    baseline = import_module("migrations.versions.0091_workspace_rls")
    predicate = " ".join(baseline.PREDICATE.split())
    assert "CREATE POLICY ah_access ON coach_requests FOR ALL" in sql
    assert "CREATE POLICY ah_workspace ON coach_requests AS RESTRICTIVE FOR ALL" in sql
    assert f"USING ( {predicate} ) WITH CHECK ( {predicate} )" in sql
    assert "WHERE oid = 'coach_bindings'::regclass" in sql
    assert (
        "IF parent.relrowsecurity THEN ALTER TABLE coach_requests ENABLE ROW LEVEL SECURITY" in sql
    )
    assert (
        "IF parent.relforcerowsecurity THEN ALTER TABLE coach_requests FORCE ROW LEVEL SECURITY"
        in sql
    )
