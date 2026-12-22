"""Synthetic Coach privacy checks. No model network, credentials or user records."""

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import JSON, Column, MetaData, Table, create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from apps.api import coach_auth
from apps.api.routes import coach_runs
from packages.agent_runtime.models import AgentRun, AgentVersion, RunStep
from packages.agent_runtime.turn_material import bind_turn_material
from packages.core.errors.handlers import install_error_handlers
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import ThreadTurn
from tests.unit.test_coach_presentation_inference import BODY, _case, _metadata
from tests.unit.test_coach_scope import scope

__all__ = ["scope"]
pytestmark = pytest.mark.asyncio
PRIVATE = "独有甲乙丙"
VIEW = {
    "v": 1,
    "blocks": [{"type": "bars", "title": PRIVATE, "labels": ["甲", "乙"], "values": [2, 3]}],
}


@pytest.mark.parametrize("mode", ["sync", "stream"])
@pytest.mark.parametrize(
    "reason",
    [
        None,
        "stop",
        "error",
        "insufficient_system_resource",
        "length",
        "content_filter",
        "refusal",
        "tool_calls",
    ],
)
async def test_only_normal_completions_store_private_view(mode, reason, caplog):
    case = _case(
        mode, "[[ui:" + json.dumps(VIEW, ensure_ascii=False) + "]]\n" + BODY, finish_reason=reason
    )
    material = replace(case.material, presentation_choices=("interactive_v1",))
    with bind_turn_material(material):
        result = await case.graph.model(case.state)
    for output in (
        result,
        case.state,
        case.graph._emit.await_args_list,
        _metadata(case.graph),
        caplog.text,
    ):
        assert PRIVATE not in repr(output)
        assert "[[ui:" not in repr(output)
    stored = case.graph.service._append_step.await_args.kwargs.get("coach_view")
    assert stored == (VIEW if reason in (None, "stop") else None)


async def test_private_projection_through_http(scope, monkeypatch):
    rows, args = scope
    workspace = rows[AgentRun]["workspace_id"]
    agent = args["agent_id"]
    thread = args["thread_id"]
    actor = rows[AgentRun]["created_by"]
    owner, conversation, other = uuid4(), uuid4(), uuid4()
    token = uuid4().hex
    rows[AgentRun].update(
        status="SUCCEEDED",
        resolved_spec_hash="a" * 64,
        final_output=BODY,
        model_step_count=1,
        tool_call_count=0,
    )
    rows[AgentVersion]["resolved_spec_hash"] = "a" * 64
    rows[ThreadTurn]["client_token"] = token
    rows[CoachRequest] = dict(
        workspace_id=workspace, thread_id=thread, client_token=token, digest="b" * 64
    )
    rows[CoachBinding] = dict(
        workspace_id=workspace,
        thread_id=thread,
        conversation_id=conversation,
        actor_id=actor,
        subject_id=owner,
        agent_id=agent,
    )
    rows[RunStep] = dict(
        id=uuid4(),
        workspace_id=workspace,
        agent_run_id=args["run_id"],
        kind="MODEL",
        sequence_number=1,
        status="SUCCEEDED",
        safe_metadata={"tool_count": 0},
        coach_view=VIEW,
    )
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
    extra = []

    @asynccontextmanager
    async def factory():
        with Session(engine) as session:
            for model, row in rows.items():
                session.execute(tables[model].insert(), row)
            for model, row in extra:
                session.execute(tables[model].insert(), row)
            yield AsyncMock(
                get=AsyncMock(side_effect=session.get),
                execute=AsyncMock(side_effect=session.execute),
                scalar=AsyncMock(side_effect=session.scalar),
            )

    app = FastAPI()
    app.include_router(coach_runs.router)
    install_error_handlers(app)
    app.state.db_session_factory = factory

    @app.middleware("http")
    async def request_id(request, call_next):
        request.state.request_id = "req"
        return await call_next(request)

    bearer = uuid4().hex
    auth = {"Authorization": "Bearer " + bearer}
    for key, value in {
        "TOKEN": bearer,
        "ACTOR_ID": actor,
        "WORKSPACE_ID": workspace,
        "AGENT_ID": agent,
    }.items():
        monkeypatch.setenv("AGENTHUB_COACH_" + key, str(value))
    base = args["context"]
    context = base.model_copy(
        update={
            "organization": base.organization.model_copy(update={"org_role": "MEMBER"}),
            "permissions": {"agent_run"},
            "workspace_role": "DEVELOPER",
        }
    )
    monkeypatch.setattr(
        coach_auth.SqlAlchemyUserRepository,
        "get_by_id",
        AsyncMock(return_value=SimpleNamespace(is_active=True)),
    )
    monkeypatch.setattr(
        coach_auth.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=context)),
    )
    path = f"/api/v1/coach/conversations/{conversation}/runs/{args['run_id']}"
    headers = {**auth, "X-Coach-Subject": str(owner)}
    try:
        async with factory() as session:
            step = await session.scalar(select(RunStep))
            with pytest.raises(InvalidRequestError):
                _ = step.coach_view
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ok = await client.get(path, headers=headers)
            assert ok.status_code == 200, ok.text
            assert ok.headers["cache-control"] == "no-store"
            assert ok.json()["interactive_view"] == VIEW
            cancelled = await client.post(path + "/cancel", headers=headers)
            assert cancelled.status_code == 200 and PRIVATE not in cancelled.text
            assert cancelled.headers["cache-control"] == "no-store"
            for h, status in [
                ({}, 401),
                (auth, 400),
                ({**auth, "X-Coach-Subject": str(other)}, 404),
            ]:
                for suffix in ("", "/stream"):
                    denied = await client.get(path + suffix, headers=h)
                    assert denied.status_code == status and PRIVATE not in denied.text
            other_conv = uuid4()
            extra.append(
                (
                    CoachBinding,
                    {**rows[CoachBinding], "thread_id": uuid4(), "conversation_id": other_conv},
                )
            )
            swapped = await client.get(
                path.replace(str(conversation), str(other_conv)), headers=headers
            )
            assert swapped.status_code == 404 and PRIVATE not in swapped.text
            for status in ("FAILED", "SUCCEEDED"):
                extra[:] = [
                    (
                        RunStep,
                        {
                            **rows[RunStep],
                            "id": uuid4(),
                            "sequence_number": 2,
                            "status": status,
                            "coach_view": None,
                        },
                    )
                ]
                stale = await client.get(path, headers=headers)
                assert stale.status_code == 200 and "interactive_view" not in stale.json()
            extra.clear()
            for model, key, value, expected in [
                (AgentRun, "status", "FAILED", 200),
                (AgentRun, "tool_call_count", 1, 200),
                (RunStep, "safe_metadata", {"tool_count": 1}, 200),
                (RunStep, "workspace_id", uuid4(), 200),
                (RunStep, "coach_view", {**VIEW, "unknown": PRIVATE}, 200),
                (AgentVersion, "resolved_spec_hash", "c" * 64, 404),
                (ThreadTurn, "agent_version_id", uuid4(), 404),
                (CoachRequest, "client_token", uuid4().hex, 404),
            ]:
                original = rows[model][key]
                rows[model][key] = value
                response = await client.get(path, headers=headers)
                assert response.status_code == expected
                assert "interactive_view" not in response.json() and PRIVATE not in response.text
                rows[model][key] = original
            rows[CoachBinding]["revoked_at"] = datetime.now(UTC)
            denied = await client.get(path, headers=headers)
            assert denied.status_code == 404 and PRIVATE not in denied.text
    finally:
        engine.dispose()
