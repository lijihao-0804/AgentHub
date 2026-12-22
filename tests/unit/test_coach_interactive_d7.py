"""D7: private interactive data stays out of shared projections and instrumentation."""

import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, inspect, select
from sqlalchemy.dialects.postgresql import JSONB, dialect
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from apps.api.coach_auth import CoachAccess
from apps.api.routes.coach_runs import CoachRunResponse, _owned_run
from apps.api.schemas.agent_runs import AgentRunResponse, RunStepResponse
from packages.agent_runtime.coach_scope import require_coach_run
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.core.errors.exceptions import AgentHubError
from packages.core.logging.json_logging import JsonFormatter
from packages.model_gateway.contracts import ModelResponse
from packages.model_gateway.gateway import _receipt_trace_attributes
from packages.observability.runs import _map_step, safe_step_metadata
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from tests.unit.test_coach_v1_replay import store

__all__ = ["store"]
_MARK = "D7Only9"
_VIEW = {"v": 1, "blocks": [{"type": "example", "kind": "sliding_window", "input": _MARK}]}


@pytest.fixture
def private_step(store):
    table = Table(
        "run_steps",
        MetaData(),
        *(
            Column(c.name, JSON() if isinstance(c.type, JSONB) else c.type)
            for c in RunStep.__table__.columns
        ),
    )
    table.create(store.engine)
    row = dict(
        workspace_id=store.rows[AgentRun]["workspace_id"],
        agent_run_id=store.run,
        kind="MODEL",
        status="SUCCEEDED",
        safe_metadata={"tool_count": 0},
        created_at=datetime.now(UTC),
        coach_view=_VIEW,
        sequence_number=1,
        id=uuid4(),
    )
    with store.engine.begin() as db:
        db.execute(table.insert(), row)
        db.execute(
            store.tables[AgentRun]
            .update()
            .values(status="SUCCEEDED", tool_call_count=0, final_output="body", model_step_count=1)
        )
    return table, row


def test_default_step_read_excludes_private_json_and_forbids_implicit_load(store, private_step):
    prop = inspect(RunStep).attrs.coach_view
    assert prop.deferred and prop.raiseload
    assert isinstance(prop.columns[0].type, JSONB)
    assert "coach_view" not in str(select(RunStep).compile(dialect=dialect()))
    with Session(store.engine) as session:
        step = session.scalars(select(RunStep)).one()
        assert "coach_view" in inspect(step).unloaded
        with pytest.raises(InvalidRequestError, match="coach_view"):
            _ = step.coach_view


def test_even_loaded_step_stays_private_in_generic_responses_and_timeline(private_step):
    _, row = private_step
    step = RunStep(**row)
    assert step.coach_view == _VIEW
    for model in (AgentRunResponse, RunStepResponse, CoachRunResponse):
        assert {"coach_view", "interactive_view"}.isdisjoint(model.model_fields)
    response = RunStepResponse.model_validate(step).model_dump_json()
    assert _MARK not in response and "coach_view" not in response
    assert _MARK not in repr(_map_step(step))


def test_no_view_in_metadata_trace_or_structured_exception_log():
    fields = {"coach_view": _VIEW, "interactive_view": _VIEW}
    assert _safe_step_metadata(fields) == safe_step_metadata(fields) == {}
    marker = "[[ui:" + json.dumps(_VIEW) + "]]"
    response = ModelResponse(content=marker + "\nbody", provider="fake", model="fake")
    assert _receipt_trace_attributes(response) == {"provider": "fake", "model": "fake"}
    exc = ValueError(marker)
    record = logging.LogRecord("coach", logging.ERROR, "", 1, marker, (), (ValueError, exc, None))
    record.__dict__.update(fields)
    rendered = JsonFormatter().format(record)
    assert _MARK not in rendered and "coach_view" not in rendered and "[[ui:" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["revoked", "reservation", "thread", "actor"])
async def test_only_live_scoped_status_reads_view(store, private_step, fault):
    async def read():
        return await require_coach_run(
            store.factory, store.context, **store.keys, run_id=store.run, status_only=True
        )

    assert (await read()).interactive_view == _VIEW
    with store.engine.begin() as db:
        if fault == "revoked":
            db.execute(store.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
        elif fault == "reservation":
            db.execute(store.tables[CoachRequest].delete())
        elif fault == "thread":
            store.keys["thread_id"] = uuid4()
        else:
            store.context.user_id = str(uuid4())
    with pytest.raises(AgentHubError) as error:
        await read()
    assert error.value.status_code == 404
    assert _MARK not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", [{"coach_view": None}, {"status": "FAILED"}, {"safe_metadata": {"tool_count": 1}}]
)
async def test_last_model_never_revives_an_earlier_private_view(store, private_step, change):
    table, row = private_step
    with store.engine.begin() as db:
        db.execute(table.insert(), row | {"id": uuid4(), "sequence_number": 2} | change)
    status = await require_coach_run(
        store.factory, store.context, **store.keys, run_id=store.run, status_only=True
    )
    assert status.interactive_view is None


@pytest.mark.asyncio
async def test_same_service_actor_other_subject_cannot_read_private_status(store, private_step):
    @asynccontextmanager
    async def factory():
        with Session(store.engine) as session:
            yield SimpleNamespace(
                get=AsyncMock(side_effect=session.get),
                execute=AsyncMock(side_effect=session.execute),
            )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(db_session_factory=factory))
    )
    binding = store.rows[CoachBinding]
    store.context.organization = SimpleNamespace(org_role="MEMBER")
    store.context.workspace_role = "DEVELOPER"
    store.context.permissions = {"agent_run"}

    async def get_status(subject):
        return await _owned_run(
            request,
            CoachAccess(store.context, subject, binding["agent_id"]),
            binding["conversation_id"],
            store.run,
            status_only=True,
        )

    assert (await get_status(binding["subject_id"])).interactive_view == _VIEW
    with pytest.raises(AgentHubError) as error:
        await get_status(uuid4())
    assert error.value.status_code == 404
    assert _MARK not in str(error.value)
