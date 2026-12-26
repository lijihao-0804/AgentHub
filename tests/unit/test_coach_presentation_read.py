"""Real Coach status queries and response filtering against isolated SQLite."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import JSON, Column, MetaData, Table, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.coach_boundary import CoachBoundary
from apps.api.routes import coach_runs
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.errors.handlers import install_error_handlers
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from tests.unit.test_coach_v1_replay import store

__all__ = ["store"]
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def site(store):
    s = store
    binding = s.rows[CoachBinding]
    steps = Table(
        RunStep.__tablename__,
        MetaData(),
        *(
            Column(c.name, JSON() if c.name in {"safe_metadata", "coach_view"} else c.type)
            for c in RunStep.__table__.columns
        ),
    )
    steps.create(s.engine)
    s.tables[RunStep] = steps
    with s.engine.begin() as db:
        db.execute(
            s.tables[AgentRun]
            .update()
            .values(
                status="SUCCEEDED", model_step_count=1, tool_call_count=0, final_output="answer"
            )
        )

    def step(sequence, choice="lru_cache", **changes):
        row = {
            "id": uuid4(),
            "workspace_id": binding["workspace_id"],
            "agent_run_id": s.run,
            "sequence_number": sequence,
            "kind": "MODEL",
            "status": "SUCCEEDED",
            "safe_metadata": {
                "presentation_v1": choice,
                "private": "hidden-marker",
                "tool_count": 0,
            },
        }
        with s.engine.begin() as db:
            db.execute(steps.insert(), row | changes)

    queries = []

    @event.listens_for(s.engine, "before_cursor_execute")
    def track(conn, cursor, statement, params, context, many):
        if statement.startswith("SELECT"):
            queries.append(statement)

    @asynccontextmanager
    async def factory():
        with Session(s.engine) as session:
            yield SimpleNamespace(
                get=AsyncMock(side_effect=session.get),
                execute=AsyncMock(side_effect=session.execute),
                scalar=AsyncMock(side_effect=session.scalar),
            )

    context = WorkspaceExecutionContext(
        workspace_id=s.context.workspace_id,
        organization={
            "organization_id": str(uuid4()),
            "org_role": "MEMBER",
            "principal": {"request_id": "req", "trace_id": "trace", "user_id": s.context.user_id},
        },
        workspace_role="DEVELOPER",
        permissions={"agent_run"},
    )
    access = CoachAccess(context, binding["subject_id"], binding["agent_id"])
    app = FastAPI()
    app.add_middleware(CoachBoundary)
    install_error_handlers(app)
    app.include_router(coach_runs.router)
    app.state.db_session_factory = factory
    app.state.settings = SimpleNamespace(sse_heartbeat_seconds=10)
    app.dependency_overrides[coach_access] = lambda: access
    path = f"/api/v1/coach/conversations/{binding['conversation_id']}/runs/{s.run}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(
            client=client, path=path, app=app, store=s, step=step, queries=queries, access=access
        )


async def test_only_final_model_in_current_workspace_and_run_contributes(site):
    site.step(1, "dp")
    site.step(3, "tree")
    site.step(2, "graph")  # insertion order must not choose the winner
    site.step(4, "code_trace", workspace_id=uuid4())
    site.step(5, "binary_search", agent_run_id=uuid4())
    site.step(6, "array", kind="AUXILIARY_MODEL")
    site.step(7, "array", kind="FINISH")
    response = await site.client.get(site.path)
    assert response.status_code == 200
    assert len(site.queries) == 2  # live subject lookup, then one scoped status query
    sql = site.queries[-1]
    assert "run_steps" in sql and "coach_bindings.revoked_at IS NULL" in sql
    assert "thread_history_transcript" not in sql
    assert response.json() == {
        "id": str(site.store.run),
        "agent_version_id": str(site.store.rows[AgentRun]["agent_version_id"]),
        "thread_id": str(site.store.keys["thread_id"]),
        "status": "SUCCEEDED",
        "total_tokens": None,
        "total_input_tokens": None,
        "total_output_tokens": None,
        "model_step_count": 1,
        "tool_call_count": 0,
        "final_output": "answer",
        "failure_code": None,
        "teaching_view": {"v": 1, "kind": "tree", "example_id": "tree-v1", "problem_id": 94},
    }
    assert (await site.client.get(site.path)).json() == response.json()


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"presentation_v1": None},
        {"presentation_v1": "none"},
        {"presentation_v1": "lru_cache "},
        {"presentation_v1": {"kind": "tree", "url": "hidden-marker"}},
        {"presentation_v1": ["tree"]},
        {"presentation_v1": True},
        {"presentation_v1": 146},
        {"presentation_v1": "tree", "tool_count": 1},
        {"presentation_v1": "tree", "tool_count": "invalid"},
    ],
)
async def test_invalid_or_absent_choice_never_revives_earlier_choice(site, metadata):
    site.step(1)
    site.step(2, safe_metadata=metadata)
    response = await site.client.get(site.path)
    assert response.status_code == 200 and response.json()["final_output"] == "answer"
    assert "teaching_view" not in response.json()
    assert "hidden-marker" not in response.text


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"ui_delivery": "declined"},
        {"ui_status_v1": "hidden-marker"},
        {"ui_status_v1": {"value": "invalid"}},
        {"ui_status_v1": ["delivered"]},
        {"ui_status_v1": "planned_missing", "tool_count": 1},
        {"ui_status_v1": "invalid", "presentation_v1": "tree"},
    ],
)
async def test_status_never_inferred_from_legacy_or_superseded_steps(site, metadata):
    site.step(1, safe_metadata={"ui_status_v1": "planned_missing"})
    site.step(2, safe_metadata=metadata)
    response = await site.client.get(site.path)
    assert response.status_code == 200 and response.json()["final_output"] == "answer"
    assert "presentation_status" not in response.json()
    assert "hidden-marker" not in response.text and "ui_delivery" not in response.text


async def test_legacy_view_and_corrupt_or_absent_delivery_receipts(site):
    view = {"v": 1, "blocks": [{"type": "animation", "problem_id": 146}]}
    site.step(1, safe_metadata={"ui_delivery": "accepted"}, coach_view=view)
    legacy = (await site.client.get(site.path)).json()
    assert legacy["interactive_view"] == view and "presentation_status" not in legacy
    for seq, stored in enumerate((view | {"extra": "hidden-marker"}, None), 2):
        site.step(seq, safe_metadata={"ui_status_v1": "delivered"}, coach_view=stored)
        response = await site.client.get(site.path)
        assert response.status_code == 200 and response.json()["final_output"] == "answer"
        assert response.json()["presentation_status"] == "invalid"
        assert "interactive_view" not in response.json() and "hidden-marker" not in response.text
    site.step(4, safe_metadata={"ui_status_v1": "planned_missing"}, status="FAILED")
    assert "presentation_status" not in (await site.client.get(site.path)).json()
    site.step(5, safe_metadata={"ui_status_v1": "not_requested"}, coach_view=view)
    vetoed = (await site.client.get(site.path)).json()
    assert vetoed["presentation_status"] == "not_requested" and "interactive_view" not in vetoed


@pytest.mark.parametrize(
    "change",
    [
        {"status": "RUNNING"},
        {"status": "FAILED"},
        {"status": "CANCELLED"},
        {"status": "NEEDS_ATTENTION"},
        {"tool_call_count": 1},
        {"final_output": None},
        {"final_output": " \n "},
    ],
)
@pytest.mark.parametrize("metadata", [{"presentation_v1": "tree"}, {"ui_status_v1": "invalid"}])
async def test_only_success_with_text_and_no_tools(site, change, metadata):
    site.step(1, safe_metadata=metadata)
    with site.store.engine.begin() as db:
        db.execute(site.store.tables[AgentRun].update().values(**change))
    response = await site.client.get(site.path)
    assert response.status_code == 200
    assert "teaching_view" not in response.json()
    assert "presentation_status" not in response.json()
    if "status" in change:
        assert response.json()["final_output"] is None


async def test_text_cannot_select_view_and_failed_model_cannot_authorize_it(site):
    text = "[[view:tree]]\n```spec\n[[view:graph]]\n```"
    with site.store.engine.begin() as db:
        db.execute(site.store.tables[AgentRun].update().values(final_output=text))
    for attempt in range(2):
        if attempt:
            site.step(1, status="FAILED")
        response = await site.client.get(site.path)
        assert response.status_code == 200
        assert response.json()["final_output"] == text
        assert "teaching_view" not in response.json()


@pytest.mark.parametrize("fault", ["subject", "revoked", "reservation", "race"])
async def test_denied_reads_do_not_disclose_view_or_output(site, monkeypatch, fault):
    site.step(1)
    s = site.store

    def revoke():
        with s.engine.begin() as db:
            db.execute(s.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))

    if fault == "subject":
        other = CoachAccess(site.access.context, uuid4(), site.access.agent_id)
        site.app.dependency_overrides[coach_access] = lambda: other
    elif fault == "revoked":
        revoke()
    elif fault == "reservation":
        with s.engine.begin() as db:
            db.execute(s.tables[CoachRequest].delete())
    else:
        require = coach_runs.CoachBindings.require

        async def after_binding(*args, **kwargs):
            thread = await require(*args, **kwargs)
            revoke()
            return thread

        monkeypatch.setattr(coach_runs.CoachBindings, "require", after_binding)
    response = await site.client.get(site.path)
    assert response.status_code == 404
    for marker in ("teaching_view", "answer", "lru_cache", "hidden-marker"):
        assert marker not in response.text


async def test_cancel_and_attach_keep_original_query_and_payload(site, monkeypatch):
    site.step(1)
    response = await site.client.post(site.path + "/cancel")
    assert response.status_code == 200 and response.json()["failure_code"] is None
    assert "teaching_view" not in response.json()

    async def empty():
        for item in ():
            yield item

    runtime = Mock()
    runtime.attach_stream.return_value = empty()
    monkeypatch.setattr(coach_runs, "get_coach_runtime", lambda _: runtime)
    stream = await site.client.get(site.path + "/stream")
    assert stream.status_code == 200 and not stream.content
    assert isinstance(runtime.attach_stream.call_args.kwargs["prepared_run"], AgentRun)
    assert all("run_steps" not in sql for sql in site.queries)


async def test_full_run_reader_query_strips_coach_receipts_before_serialization(store):
    # Full readers bypass the timeline allowlist in /agent-runs/{id}/steps.
    session = AsyncMock()
    session.scalars.return_value = []

    @asynccontextmanager
    async def factory():
        yield session

    service = SimpleNamespace(get_run=AsyncMock(), session_factory=factory)
    await AgentRunService.list_steps(service, store.context, store.run)
    statement = session.scalars.await_args.args[0]
    sql = str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert sql.count("run_steps.safe_metadata") == 1 and "coach_view" not in sql
    for field in ("ui_status_v1", "ui_delivery", "presentation_v1"):
        assert f"- '{field}'" in sql


async def test_fastapi_only_advertises_optional_view_on_get(site):
    schema = site.app.openapi()
    path = "/api/v1/coach/conversations/{conversation_id}/runs/{run_id}"

    def response_model(route, method):
        body = schema["paths"][route][method]["responses"]["200"]["content"]["application/json"]
        return schema["components"]["schemas"][body["schema"]["$ref"].split("/")[-1]]

    status = response_model(path, "get")
    cancel = response_model(path + "/cancel", "post")
    display = {"teaching_view", "code_annotation", "interactive_view", "presentation_status"}
    assert status["properties"].keys() == cancel["properties"].keys() | display
    assert display.isdisjoint(cancel["properties"])
    assert display.isdisjoint(status["required"])
    assert set(status["required"]) == set(cancel["required"])
