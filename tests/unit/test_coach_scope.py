"""Exercise the coach scope query against isolated, deliberately inconsistent rows."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from packages.agent_runtime.coach_scope import require_coach_run
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.threads.models import AgentThread, ThreadTurn


@pytest.fixture
def scope():
    workspace, creator, agent, thread, turn, version, run = (uuid4() for _ in range(7))
    context = WorkspaceExecutionContext(
        workspace_id=str(workspace),
        organization={
            "organization_id": str(uuid4()),
            "org_role": "member",
            "principal": {"user_id": str(creator), "request_id": "req", "trace_id": "trace"},
        },
    )
    rows = {
        AgentRun: dict(
            id=run,
            thread_id=thread,
            thread_turn_id=turn,
            agent_version_id=version,
            created_by=creator,
            input_text="question",
            is_evaluation=False,
            status="RUNNING",
        ),
        ThreadTurn: dict(
            id=turn,
            thread_id=thread,
            agent_run_id=run,
            agent_version_id=version,
            user_input="question",
            legacy_recovery_required=False,
        ),
        AgentThread: dict(id=thread, agent_id=agent, created_by=creator),
        AgentVersion: dict(id=version, agent_id=agent, created_by=uuid4()),
    }
    for row in rows.values():
        row["workspace_id"] = workspace

    # Keep ORM column types but omit PostgreSQL defaults and foreign keys so
    # each broken link can be tested independently in memory.
    engine = create_engine("sqlite://")
    metadata = MetaData()
    tables = {
        model: Table(
            model.__tablename__,
            metadata,
            *(
                Column(c.name, JSON() if isinstance(c.type, JSONB) else c.type)
                for c in model.__table__.columns
            ),
        )
        for model in rows
    }
    metadata.create_all(engine)

    @asynccontextmanager
    async def factory():
        with Session(engine) as session:
            for model, row in rows.items():
                session.execute(tables[model].insert(), row)
            yield AsyncMock(scalar=AsyncMock(side_effect=session.scalar))

    yield (
        rows,
        dict(
            session_factory=factory, context=context, thread_id=thread, agent_id=agent, run_id=run
        ),
    )
    engine.dispose()


@pytest.mark.asyncio
async def test_service_can_read_bound_run_published_by_another_user(scope):
    _, args = scope
    run = await require_coach_run(**args)
    assert isinstance(run, AgentRun)
    assert run.id == args["run_id"]
    assert run.status == "RUNNING"


async def _assert_hidden(args):
    with pytest.raises(AgentHubError) as error:
        await require_coach_run(**args)
    assert (error.value.status_code, error.value.code, error.value.message) == (
        404,
        "AGENT_RUN_NOT_FOUND",
        "The agent run was not found.",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [AgentRun, ThreadTurn, AgentThread, AgentVersion])
@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_foreign_workspace_row(scope, model, missing):
    rows, args = scope
    if missing:
        del rows[model]
    else:
        rows[model]["workspace_id"] = uuid4()
    await _assert_hidden(args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,field,value",
    [
        (AgentRun, "created_by", uuid4()),
        (AgentThread, "created_by", uuid4()),
        (AgentRun, "is_evaluation", True),
        (AgentRun, "thread_id", uuid4()),
        (AgentRun, "thread_id", None),
        (AgentRun, "thread_turn_id", uuid4()),
        (AgentRun, "agent_version_id", uuid4()),
        (ThreadTurn, "agent_run_id", uuid4()),
        (ThreadTurn, "agent_run_id", None),
        (ThreadTurn, "agent_version_id", uuid4()),
        (ThreadTurn, "thread_id", uuid4()),
        (ThreadTurn, "legacy_recovery_required", True),
        (ThreadTurn, "user_input", "different"),
        (AgentThread, "agent_id", uuid4()),
        (AgentVersion, "agent_id", uuid4()),
    ],
)
async def test_mismatched_binding(scope, model, field, value):
    rows, args = scope
    rows[model][field] = value
    await _assert_hidden(args)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["thread_id", "agent_id", "run_id"])
async def test_valid_run_outside_requested_scope(scope, key):
    _, args = scope
    args[key] = uuid4()
    await _assert_hidden(args)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"execution_origin": "EVALUATION"}, {"workspace_id": "bad"}])
async def test_invalid_service_context(scope, change):
    _, args = scope
    args["context"] = args["context"].model_copy(update=change)
    await _assert_hidden(args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_id", [None, "invalid", str(uuid4())], ids=["missing", "bad", "other"]
)
async def test_service_principal_required(scope, user_id):
    _, args = scope
    data = args["context"].model_dump()
    data["organization"]["principal"]["user_id"] = user_id
    args["context"] = WorkspaceExecutionContext.model_validate(data)
    await _assert_hidden(args)
