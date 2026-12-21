"""Check the binding contract and Alembic SQL without opening a connection."""

from importlib import import_module
from io import StringIO

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from packages.agent_runtime.models import Agent
from packages.control_plane.models import User
from packages.threads.coach_models import CoachBinding

migration = import_module("migrations.versions.0102_coach_bindings")


def _sql(step) -> str:
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        step()
    return " ".join(output.getvalue().split())


def test_coach_reservation_identity() -> None:
    table = CoachBinding.__table__
    assert table.name == "coach_bindings"
    assert list(table.primary_key.columns.keys()) == ["workspace_id", "conversation_id"]
    for key in (
        "workspace_id",
        "conversation_id",
        "subject_id",
        "agent_id",
        "actor_id",
        "thread_id",
    ):
        assert isinstance(table.c[key].type, sa.Uuid)
        assert not table.c[key].nullable
    assert not table.c.thread_id.foreign_keys
    assert not table.c.subject_id.foreign_keys
    assert any(
        isinstance(c, sa.UniqueConstraint) and list(c.columns.keys()) == ["thread_id"]
        for c in table.constraints
    )
    assert {fk.column for fk in table.foreign_keys} == {
        Agent.__table__.c.workspace_id,
        Agent.__table__.c.id,
        User.__table__.c.id,
    }
    assert not table.c.created_at.nullable and table.c.created_at.server_default is not None
    assert table.c.revoked_at.nullable and table.c.revoked_at.server_default is None
    assert table.c.created_at.type.timezone and table.c.revoked_at.type.timezone
    assert ("workspace_id", "subject_id") in {tuple(i.columns.keys()) for i in table.indexes}


def test_coach_migration_matches_model_and_reverts() -> None:
    assert migration.revision == "0102_coach_bindings"
    assert migration.down_revision == "0101_run_evaluation_origin"
    sql = _sql(migration.upgrade)
    table = CoachBinding.__table__
    for ddl in [CreateTable(table), *(CreateIndex(index) for index in table.indexes)]:
        expected = str(ddl.compile(dialect=postgresql.dialect()))
        assert " ".join(expected.split()) in sql
    assert _sql(migration.downgrade) == "DROP TABLE coach_bindings;"


def test_coach_workspace_policies_follow_existing_enforcement() -> None:
    sql = _sql(migration.upgrade)
    assert "CREATE POLICY ah_access ON coach_bindings FOR ALL" in sql
    assert "CREATE POLICY ah_workspace ON coach_bindings AS RESTRICTIVE FOR ALL" in sql
    baseline = import_module("migrations.versions.0091_workspace_rls")
    predicate = " ".join(baseline.PREDICATE.split())
    assert f"USING ( {predicate} ) WITH CHECK ( {predicate} )" in sql
    assert "WHERE oid = 'agent_runs'::regclass" in sql
    assert (
        "IF parent.relrowsecurity THEN ALTER TABLE coach_bindings ENABLE ROW LEVEL SECURITY" in sql
    )
    assert (
        "IF parent.relforcerowsecurity THEN ALTER TABLE coach_bindings FORCE ROW LEVEL SECURITY"
        in sql
    )
