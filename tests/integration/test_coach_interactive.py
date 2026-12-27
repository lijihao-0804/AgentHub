"""Interactive Coach round trip through ASGI, the real runtime and isolated PostgreSQL."""

from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Text, cast, func, select

from apps.api.error_handlers import install_error_handlers
from apps.api.knowledge_dependencies import get_agent_run_workspace_context
from apps.api.routes import agent_runs, runs
from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime import AgentRunService
from packages.core.execution_context.models import WorkspaceExecutionContext
from tests.integration.test_coach_chat import _events
from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_presentation import _check_step, _check_text, _post, _script
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_QUESTION = "请动画演示第146题 LRU 淘汰。"
_ANSWER = "容量为 2，依次写入键 1 和键 2。再读键 1 后，写入键 3 会淘汰键 2。"
_VIEW = {"v": 1, "blocks": [{"type": "animation", "problem_id": 146}]}
_PRIVATE = ("[[ui:", "interactive_view", "coach_view", "blocks", "problem_id", "animation")
_RECEIPT = ("presentation_status", "ui_status_v1", "ui_delivery")


def _body():
    return {"input_text": _QUESTION, "client_token": uuid4().hex, "presentation": "interactive-v1"}


def _chunks(problem):
    # Break the control prefix, JSON number, closing delimiter and newline across deltas.
    return (
        "[",
        "[u",
        'i:{"v":1,"blocks":[{"type":"animation","problem_id":',
        str(problem)[:1],
        str(problem)[1:] + "}]}]",
        "]",
        "\n",
        _ANSWER[:8],
        _ANSWER[8:],
    )


def _visible(events, *, live):
    _check_text(events, _ANSWER, live=live)
    _absent((*_PRIVATE, *_RECEIPT), events)


async def _storage(factory, thread, run, turn, expected):
    await _check_step(factory, run, None)
    # _check_storage selects whole rows, including the intentionally private column.
    await _check_storage(factory, thread, {run: (turn, _QUESTION)}, ("[[ui:", "interactive_view"))
    async with factory() as session:
        rows = (
            await session.execute(
                select(
                    RunStep.workspace_id,
                    RunStep.kind,
                    RunStep.safe_metadata,
                    RunStep.coach_view,
                    RunStep.coach_view.is_(None).label("sql_null"),
                    cast(func.pg_typeof(RunStep.coach_view), Text).label("storage_type"),
                ).where(RunStep.agent_run_id == run)
            )
        ).all()
    assert rows
    for row in rows:
        assert row.storage_type == "jsonb"
        _absent(_PRIVATE, row.safe_metadata)
        view = expected if row.kind == "MODEL" else None
        assert row.coach_view == view
        assert row.sql_null is (view is None)
    return rows[0].workspace_id


async def _ordinary_control(factory, workspace, run):
    # Keep workspace, actor and version fixed. A standalone Run has no
    # reserved Coach thread and must retain the ordinary role projections.
    ordinary = uuid4()
    async with factory.begin() as session:
        source = await session.get(AgentRun, run)
        assert source.workspace_id == workspace and source.thread_id is not None
        session.add(
            AgentRun(
                id=ordinary,
                workspace_id=workspace,
                agent_version_id=source.agent_version_id,
                resolved_spec_hash=source.resolved_spec_hash,
                created_by=source.created_by,
                input_text="Standalone projection control",
                final_output=_ANSWER,
                status="SUCCEEDED",
                model_step_count=1,
                completed_at=func.now(),
            )
        )
        await session.flush()
        session.add(
            RunStep(
                workspace_id=workspace,
                agent_run_id=ordinary,
                sequence_number=1,
                kind="MODEL",
                status="SUCCEEDED",
                # Exercise redaction on a visible row, independently of the 404s.
                safe_metadata={"ui_status_v1": "delivered", "ui_delivery": "animation"},
                coach_view=_VIEW,
            )
        )
    return ordinary


async def _management_reads(factory, workspace, run, *, client, conversation, owner, markers=()):
    # Exercise ordinary workspace routers separately from the Coach-only HTTP boundary.
    ordinary = await _ordinary_control(factory, workspace, run)
    # The owner's Coach status lookup must not accept an ordinary Run either.
    foreign = await client.get(f"{conversation}/runs/{ordinary}", headers=owner)
    assert foreign.status_code == 404, foreign.text
    hidden = (*_PRIVATE, *_RECEIPT, *markers, _QUESTION, _ANSWER)
    _absent(hidden, foreign.text)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(agent_runs.router)
    app.include_router(runs.router)
    app.state.db_session_factory = factory
    app.dependency_overrides[get_agent_run_workspace_context] = lambda: app.state.reader
    service = AgentRunService(factory, **run_policies())
    app.state.agent_run_service = service
    root = f"/api/v1/workspaces/{workspace}"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as admin:
            for role, permissions in (
                ("DEVELOPER", {"workspace_read", "agent_run"}),
                ("VIEWER", {"workspace_read"}),
            ):
                app.state.reader = WorkspaceExecutionContext(
                    organization={
                        "organization_id": str(uuid4()),
                        "org_role": "MEMBER",
                        "principal": {
                            "user_id": str(uuid4()),
                            "request_id": "req",
                            "trace_id": "trace",
                        },
                    },
                    workspace_id=str(workspace),
                    workspace_role=role,
                    permissions=permissions,
                )

                for prefix in ("agent-runs", "runs"):
                    for suffix in ("", "/steps"):
                        denied = await admin.get(f"{root}/{prefix}/{run}{suffix}")
                        assert denied.status_code == 404, denied.text
                        assert denied.json()["error"]["code"] == "AGENT_RUN_NOT_FOUND"
                        _absent((*hidden, str(run)), denied.text)

                    path = f"{root}/{prefix}/{ordinary}"
                    detail = await admin.get(path)
                    steps = await admin.get(path + "/steps")
                    for response in (detail, steps):
                        assert response.status_code == 200, response.text
                        _absent((*_PRIVATE, *_RECEIPT), response.json())
                    assert detail.json()["id"] == str(ordinary)
                    if prefix == "agent-runs":
                        assert detail.json()["final_output"] == (
                            _ANSWER if role == "DEVELOPER" else None
                        )
                        assert any(step["kind"] == "MODEL" for step in steps.json())
                    else:
                        assert steps.json()["items"]
    finally:
        await service.stream_registry.aclose()


async def _denied(client, path, target, headers, body):
    for response in (
        await client.get(target, headers=headers),
        await client.get(target + "/stream?after_sequence=0", headers=headers),
        await client.post(path + "/turns/stream", headers=headers, json=body),
    ):
        assert response.status_code == 404, response.text
        _absent((*_PRIVATE, *_RECEIPT, _QUESTION, _ANSWER), response.text)


async def test_interactive_animation_only_in_owner_status(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, _chunks(146))
    body = _body()
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, body)
        _visible(live, live=True)
        target = f"{path}/runs/{run}"
        status = await client.get(target, headers=owner)
        assert status.status_code == 200, status.text
        result = status.json()
        assert result["id"] == str(run) and result["thread_id"] == str(thread)
        assert result["status"] == "SUCCEEDED" and result["final_output"] == _ANSWER
        assert result["model_step_count"] == 1 and result["tool_call_count"] == 0
        assert result["interactive_view"] == _VIEW
        assert result["presentation_status"] == "delivered"
        _absent(("ui_status_v1", "ui_delivery", "accepted"), result)
        _absent(("coach_view", "[[ui:", "teaching_view", "code_annotation"), result)

        replay_run, replay_turn, replay = await _post(client, path, owner, body)
        assert (replay_run, replay_turn) == (run, turn)
        _visible(replay, live=False)
        cursor = live[0]["sequence"]
        tail = _events(
            await client.get(f"{target}/stream?after_sequence={cursor}", headers=owner), run
        )
        assert tail[0]["sequence"] > cursor
        _visible(tail, live=False)
        assert tail[-1]["event_id"] == replay[-1]["event_id"] == live[-1]["event_id"]
        assert (await client.get(target, headers=owner)).json() == result
        workspace = await _storage(db_factory, thread, run, turn, _VIEW)
        await _management_reads(
            db_factory, workspace, run, client=client, conversation=path, owner=owner
        )
        await _denied(client, path, target, {**owner, "X-Coach-Subject": str(uuid4())}, body)
        assert (await client.delete(path, headers=owner)).status_code == 204
        await _denied(client, path, target, owner, body)
        assert len(model.requests) == 1


async def test_other_catalog_problem_drops_animation_but_keeps_answer(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, _chunks(207))
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, _body())
        _visible(live, live=True)
        status = await client.get(f"{path}/runs/{run}", headers=owner)
        assert status.status_code == 200, status.text
        result = status.json()
        assert result["status"] == "SUCCEEDED" and result["final_output"] == _ANSWER
        assert result["presentation_status"] == "invalid"
        _absent(("ui_status_v1", "ui_delivery", "input_mismatch"), result)
        _absent((*_PRIVATE, "teaching_view", "code_annotation"), result)
        await _storage(db_factory, thread, run, turn, None)
        assert len(model.requests) == 1


async def test_interactive_gaps_keep_prose_without_redispatch(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    cases = (
        ("只用文字解释 LRU，不要动画。", "[[ui:none]]\n", "not_requested"),
        (_QUESTION, "", "planned_missing"),
        (_QUESTION, "[[ui:none]]\n", "planned_missing"),
        (_QUESTION, '[[ui:{"v":1,"blocks":[],"private":"HiddenTag"}]]\n', "invalid"),
        ("请用饼图展示甲乙的占比。", "[[ui:none]]\n", "unsupported"),
    )
    _script(monkeypatch, model, *((prefix, _ANSWER) for _, prefix, _ in cases))
    async with client:
        path, _ = await _open(client, owner)
        for count, (question, _, expected) in enumerate(cases, 1):
            body = _body() | {"input_text": question}
            run, turn, live = await _post(client, path, owner, body)
            _visible(live, live=True)
            target = f"{path}/runs/{run}"
            status = await client.get(target, headers=owner)
            assert status.status_code == 200, status.text
            result = status.json()
            assert result["status"] == "SUCCEEDED" and result["final_output"] == _ANSWER
            assert result["presentation_status"] == expected and result["model_step_count"] == 1
            _absent((*_PRIVATE, "ui_delivery", "ui_status_v1", "HiddenTag", question), result)
            same_run, same_turn, replay = await _post(client, path, owner, body)
            assert (same_run, same_turn) == (run, turn)
            _visible(replay, live=False)
            assert (await client.get(target, headers=owner)).json() == result
            assert len(model.requests) == count
