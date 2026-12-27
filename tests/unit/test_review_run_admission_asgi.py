"""Exercise the real FastAPI dependency stack and ASGI send boundary."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from starlette.requests import ClientDisconnect

from apps.api.app import create_app
from apps.api.knowledge_dependencies import get_agent_run_queue, get_agent_run_workspace_context
from apps.api.routes import agent_runs, threads
from packages.core.config.settings import Settings
from tests.unit.test_durable_run_stream import make_event

pytestmark = pytest.mark.asyncio

WORKSPACE, VERSION, THREAD, RUN = uuid4(), uuid4(), uuid4(), uuid4()
ROOT = f"/api/v1/workspaces/{WORKSPACE}"
RUNS = f"{ROOT}/agent-versions/{VERSION}/runs"
TURNS = f"{ROOT}/threads/{THREAD}/turns"
FOLLOW = f"{ROOT}/agent-runs/{RUN}/stream"


@pytest.fixture
def api(monkeypatch):
    app = create_app(
        Settings(
            testing=True,
            run_execution_in_worker=False,
            run_admission_enabled=True,
            run_admission_max_inflight=1,
            run_admission_max_queue_depth=0,
            run_admission_retry_after_seconds=3,
        )
    )
    app.state.db_session_factory = Mock(side_effect=AssertionError("unexpected DB access"))
    context = SimpleNamespace(
        workspace_id=str(WORKSPACE), request_id="request", permissions={"agent_run"}
    )
    auth = Mock(return_value=context)
    queue = SimpleNamespace(enqueue=AsyncMock())
    resolve_queue = Mock(return_value=queue)
    app.dependency_overrides[get_agent_run_workspace_context] = lambda: auth()
    app.dependency_overrides[get_agent_run_queue] = lambda: resolve_queue()
    run = SimpleNamespace(id=RUN, agent_version_id=VERSION)
    prepared = SimpleNamespace(run_id=RUN, run=run)
    turns = SimpleNamespace(
        resolve_agent_version=AsyncMock(return_value=(None, VERSION)),
        open_submission=AsyncMock(
            return_value=(SimpleNamespace(id=uuid4(), user_input="hello"), None)
        ),
        ensure_stream_run=AsyncMock(return_value=prepared),
    )
    lifecycle = []

    async def events(*args, **kwargs):
        lifecycle.append("start")
        try:
            yield make_event(1)
            yield make_event(2)
        finally:
            lifecycle.append("close")

    service = SimpleNamespace(
        prepare_stream=AsyncMock(return_value=run),
        prepare_attach_stream=AsyncMock(return_value=run),
        stream=events,
        attach_stream=events,
        close_unstarted_stream=AsyncMock(),
    )
    monkeypatch.setattr(agent_runs, "_service", lambda _: service)
    monkeypatch.setattr(threads, "_service", lambda _: turns)
    monkeypatch.setattr(threads, "get_production_agent_run_service", lambda _: service)
    return SimpleNamespace(
        app=app,
        controller=app.state.run_admission_controller,
        context=context,
        auth=auth,
        queue=queue,
        resolve_queue=resolve_queue,
        lifecycle=lifecycle,
        service=service,
        prepared=prepared,
    )


async def _post_stream(api, path, fail_at=None):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "POST",
        "path": path + "/stream",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    sent = []
    disconnect = asyncio.Event()
    if fail_at == "receive":
        scope["asgi"]["spec_version"] = "2.3"

    body_received = False

    async def receive():
        nonlocal body_received
        if not body_received:
            body_received = True
            return {"type": "http.request", "body": b'{"input_text":"hello"}'}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        assert api.controller.snapshot().inflight == 1
        sent.append(message)
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            if fail_at == "receive":
                disconnect.set()
                await asyncio.Event().wait()
        if len(sent) == fail_at:
            raise OSError("client gone")

    async with asyncio.timeout(3):
        if isinstance(fail_at, int):
            with pytest.raises(ClientDisconnect):
                await api.app(scope, receive, send)
            assert len(sent) == fail_at
        else:
            await api.app(scope, receive, send)
            if fail_at is None:
                assert len(sent) == 4 and not sent[-1]["more_body"]
    assert api.controller.snapshot().inflight == 0


@pytest.mark.parametrize("path", [RUNS, TURNS], ids=["version", "thread"])
@pytest.mark.parametrize("fail_at", [1, 2, 3, None, "receive"])
async def test_stream_admission_covers_all_sends_and_disconnect(api, path, fail_at):
    await _post_stream(api, path, fail_at)
    if fail_at in (1, "receive"):
        assert api.lifecycle == []
        api.service.close_unstarted_stream.assert_awaited_once_with(api.context, run_id=RUN)
    else:
        assert api.lifecycle == ["start", "close"]
        api.service.close_unstarted_stream.assert_not_awaited()
    await _post_stream(api, path)
    assert api.controller.snapshot().accepted == 2


@pytest.mark.parametrize("path", [RUNS, TURNS], ids=["version", "thread"])
async def test_worker_dispatch_survives_header_failure(api, path):
    api.app.state.settings = api.app.state.settings.model_copy(
        update={"run_execution_in_worker": True}
    )
    await _post_stream(api, path, 1)
    api.queue.enqueue.assert_awaited_once()
    api.service.close_unstarted_stream.assert_not_awaited()


async def test_reused_turn_header_failure_does_not_terminate_owner(api):
    api.prepared.run = None
    await _post_stream(api, TURNS, 1)
    api.queue.enqueue.assert_not_awaited()
    api.service.close_unstarted_stream.assert_not_awaited()


async def test_saturated_creation_rejects_before_auth_but_allows_follow(api):
    async with (
        api.controller.admit(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client,
    ):
        for path in (RUNS, RUNS + "/stream", TURNS, TURNS + "/stream"):
            response = await client.post(path, json={"input_text": "hello"})
            assert response.status_code == 429
            assert response.headers["retry-after"] == "3"
            assert response.json()["error"]["code"] == "RATE_LIMITED"
        api.auth.assert_not_called()
        api.app.state.db_session_factory.assert_not_called()
        api.resolve_queue.assert_not_called()
        api.queue.enqueue.assert_not_awaited()
        assert api.controller.snapshot().rejected_queue_full == 4
        follow = await client.get(FOLLOW)
        assert follow.status_code == 200
        assert api.lifecycle == ["start", "close"]
        assert api.controller.snapshot().inflight == 1
        assert api.controller.snapshot().accepted == 1
