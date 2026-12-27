"""Private view persistence, terminal projection and ordinary timeline isolation."""

import os
from datetime import UTC, datetime
from importlib import import_module
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from apps.api.schemas.agent_runs import RunStepResponse
from packages.agent_runtime.coach_scope import _status_columns, require_coach_run
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.core.errors.exceptions import AgentHubError
from packages.observability.runs import _map_step
from packages.threads.coach_models import CoachBinding
from tests.unit.test_coach_v1_replay import store

__all__ = ["store"]

migration = import_module("migrations.versions.0104_coach_view")
VIEW = {"v": 1, "blocks": [{"type": "example", "kind": "sliding_window", "input": "D3private"}]}


def test_migration_and_default_reads():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    head = scripts.get_current_head()
    assert head == "0112_knowledge_retention"
    assert scripts.get_revision(head).down_revision == "0111_trigger_paths"
    assert scripts.get_revision("0111_trigger_paths").down_revision == "0110_workspace_guards"
    assert scripts.get_revision("0110_workspace_guards").down_revision == "0109_org_invites"
    assert scripts.get_revision("0109_org_invites").down_revision == "0108_business_trials"
    assert scripts.get_revision("0108_business_trials").down_revision == "0107_sandbox_v2"
    assert scripts.get_revision("0107_sandbox_v2").down_revision == "0106_external_evaluation"
    assert scripts.get_revision("0106_external_evaluation").down_revision == "0105_voice_turns"
    assert (
        scripts.get_revision("0105_voice_turns").down_revision
        == migration.revision
        == "0104_coach_view"
    )
    assert migration.down_revision == "0103_coach_requests"
    col = RunStep.__table__.c.coach_view
    assert col.nullable and isinstance(col.type, JSONB) and col.type.none_as_null
    assert "coach_view" not in str(sa.select(RunStep))
    assert "D3private" not in repr(RunStep(coach_view=VIEW))
    assert not _safe_step_metadata({"coach_view": VIEW, "interactive_view": VIEW})


def _step(workspace, run, seq, **changes):
    row = dict(
        id=uuid4(),
        workspace_id=workspace,
        agent_run_id=run,
        sequence_number=seq,
        kind="MODEL",
        status="SUCCEEDED",
        safe_metadata={"tool_count": 0},
        coach_view=VIEW,
        created_at=datetime.now(UTC),
    )
    return row | changes


@pytest.fixture
def timeline(store):
    table = sa.Table(
        "run_steps",
        sa.MetaData(),
        *(
            sa.Column(c.name, sa.JSON() if isinstance(c.type, JSONB) else c.type)
            for c in RunStep.__table__.columns
        ),
    )
    table.create(store.engine)
    workspace = store.rows[AgentRun]["workspace_id"]
    with store.engine.begin() as db:
        db.execute(store.tables[AgentRun].update().values(status="SUCCEEDED", tool_call_count=0))
        db.execute(table.insert(), _step(workspace, store.run, 1))

    async def status():
        return await require_coach_run(
            store.factory, store.context, **store.keys, run_id=store.run, status_only=True
        )

    return table, workspace, status


@pytest.mark.asyncio
async def test_only_live_owner_and_latest_model(store, timeline):
    table, workspace, status = timeline
    with store.engine.begin() as db:
        for row in (
            _step(workspace, store.run, 2, kind="FINISH", coach_view=None),
            _step(uuid4(), store.run, 3, coach_view=None),
            _step(workspace, uuid4(), 4, coach_view=None),
        ):
            db.execute(table.insert(), row)
    result = await status()
    assert result.interactive_view == VIEW and result.presentation_kind is None
    with store.engine.begin() as db:
        db.execute(store.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
    with pytest.raises(AgentHubError) as caught:
        await status()
    assert caught.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "FAILED"},
        {"safe_metadata": {"tool_count": 1}},
        {"safe_metadata": {"tool_count": "invalid"}},
        {"coach_view": None},
        {"coach_view": None, "safe_metadata": {"presentation_v1": "lru_cache"}},
    ],
)
async def test_no_backtracking(store, timeline, changes):
    table, workspace, status = timeline
    with store.engine.begin() as db:
        db.execute(table.insert(), _step(workspace, store.run, 2, **changes))
    result = await status()
    assert result.interactive_view is None
    assert result.presentation_kind == changes.get("safe_metadata", {}).get("presentation_v1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes", [{"status": "RUNNING"}, {"status": "FAILED"}, {"tool_call_count": 1}]
)
async def test_run_gate(store, timeline, changes):
    with store.engine.begin() as db:
        db.execute(store.tables[AgentRun].update().values(**changes))
    assert (await timeline[2]()).interactive_view is None


def test_management_read_does_not_load_view(store, timeline):
    with Session(store.engine) as session:
        step = session.scalars(sa.select(RunStep)).one()
        assert "coach_view" in sa.inspect(step).unloaded
        with pytest.raises(sa.exc.InvalidRequestError):
            _ = step.coach_view
        public = RunStepResponse.model_validate(step).model_dump_json()
        assert "coach_view" not in public and "D3private" not in public
        event = _map_step(step)
        assert event is not None and "D3private" not in repr(event.metadata)
        session.refresh(step, ["coach_view"])
        assert step.coach_view == VIEW
        assert RunStepResponse.model_validate(step).model_dump_json() == public
        assert _map_step(step) == event


@pytest.mark.integration
def test_pg_round_trip_and_legacy_rows():
    url = os.environ.get("AGENTHUB_TEST_DATABASE_URL")
    if not url:
        pytest.skip("isolated PostgreSQL required")
    engine = sa.create_engine(sa.make_url(url).set(drivername="postgresql+psycopg"))
    workspace, run = uuid4(), uuid4()
    try:
        with engine.connect() as db:
            # Temporary names shadow any migrated tables. No shared schema writes.
            db.exec_driver_sql("SET LOCAL search_path = pg_temp")
            db.exec_driver_sql(
                "CREATE TEMP TABLE agent_runs (id uuid, workspace_id uuid, thread_id uuid, "
                "agent_version_id uuid, status text, total_tokens int, total_input_tokens int, "
                "total_output_tokens int, model_step_count int, tool_call_count int, "
                "final_output text, failure_code text)"
            )
            db.exec_driver_sql(
                "CREATE TEMP TABLE run_steps (id uuid, workspace_id uuid, agent_run_id uuid, "
                "sequence_number int, kind text, status text, safe_metadata jsonb, "
                "created_at timestamptz)"
            )
            db.exec_driver_sql(
                "INSERT INTO agent_runs (id,workspace_id,status,tool_call_count) "
                "VALUES (%s,%s,'SUCCEEDED',0)",
                (run, workspace),
            )
            db.exec_driver_sql(
                "INSERT INTO run_steps (workspace_id,agent_run_id,sequence_number,kind,status,"
                "safe_metadata) VALUES (%s,%s,1,'MODEL','SUCCEEDED',"
                '\'{"presentation_v1":"dp"}\')',
                (workspace, run),
            )
            with Operations.context(MigrationContext.configure(db)):
                migration.upgrade()
                query = sa.select(*_status_columns())
                legacy = db.execute(query).one()
                assert legacy.presentation_kind == "dp" and legacy.interactive_view is None
                db.execute(RunStep.__table__.insert(), _step(workspace, run, 2))
                result = db.execute(query).one()
                assert result.interactive_view == VIEW and result.presentation_kind is None
                db.execute(RunStep.__table__.insert(), _step(workspace, run, 3, status="FAILED"))
                assert db.execute(query).one().interactive_view is None
                migration.downgrade()
                rows = db.exec_driver_sql("SELECT * FROM run_steps")
                assert "coach_view" not in rows.keys() and len(rows.all()) == 3
    finally:
        engine.dispose()
