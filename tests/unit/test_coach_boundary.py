import json
from unittest.mock import AsyncMock

import pytest

from apps.api.coach_boundary import CoachBoundary

pytestmark = pytest.mark.asyncio
WORKSPACE = "03490e45-81d2-4591-aa34-a1d6148e289e"
VERSION = "592b8858-c12c-4e0b-963d-504adc568227"
BASE = f"/api/v1/workspaces/{WORKSPACE}"
RUN = f"{BASE}/agent-versions/{VERSION}/runs"
CONVERSATION = "/api/v1/coach/conversations/2a21ab2a-0292-464e-9fd1-d291b17e4439"
COACH_RUN = f"{CONVERSATION}/runs/6148a080-694a-4870-af68-b641265dab76"
PROPOSALS = f"{CONVERSATION}/proposals"
HEALTH = "/api/v1/health"


@pytest.fixture
def boundary(monkeypatch):
    monkeypatch.setenv("AGENTHUB_COACH_WORKSPACE_ID", WORKSPACE)
    monkeypatch.setenv("AGENTHUB_COACH_LEGACY_VERSION_ID", VERSION)
    return CoachBoundary(AsyncMock())


async def invoke(boundary, method="GET", path=HEALTH, **extra):
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "headers": [(b"authorization", b"Bearer secret-marker")],
        "query_string": b"token=secret-marker",
        **extra,
    }
    receive, send = AsyncMock(), AsyncMock()
    await boundary(scope, receive, send)
    receive.assert_not_awaited()
    return [call.args[0] for call in send.await_args_list]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", HEALTH),
        ("GET", "/api/v1/ready"),
        ("POST", "/api/v1/auth/login"),
        ("POST", RUN),
        ("PUT", CONVERSATION),
        ("DELETE", CONVERSATION),
        ("POST", CONVERSATION + "/turns/stream"),
        ("POST", PROPOSALS),
        ("GET", COACH_RUN),
        ("GET", COACH_RUN + "/stream"),
        ("POST", COACH_RUN + "/cancel"),
    ],
)
async def test_passes_only_exact_routes(boundary, method, path):
    assert await invoke(boundary, method, path) == []
    boundary.app.assert_awaited_once()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("HEAD", HEALTH),
        ("OPTIONS", CONVERSATION),
        ("GET", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/register"),
        ("GET", "/metrics"),
        ("GET", "/openapi.json"),
        ("GET", f"{BASE}/threads"),
        ("GET", RUN),
        ("POST", RUN.replace(WORKSPACE, VERSION)),
        ("POST", RUN.replace(VERSION, WORKSPACE)),
        ("POST", RUN + "/stream"),
        ("PUT", "/api/v1/coach/conversations/secret-marker"),
        ("PUT", CONVERSATION + "/"),
        ("PUT", CONVERSATION + "/../admin"),
        ("PUT", CONVERSATION.replace("/coach/", "/coach//")),
        ("PUT", CONVERSATION.replace("/coach/", "/coach\\")),
        ("GET", CONVERSATION + "/turns/stream"),
        ("POST", CONVERSATION + "/turns"),
        ("POST", CONVERSATION + "/turns/stream/"),
        ("POST", CONVERSATION[:-1] + "/turns/stream"),
        *((method, PROPOSALS) for method in ("GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS")),
        ("POST", CONVERSATION[:-1] + "/proposals"),
        ("POST", "/api/v1/coach/conversations/00000000-0000-0000-0000-000000000000/proposals"),
        ("POST", CONVERSATION + "//proposals"),
        ("POST", CONVERSATION + "/Proposals"),
        ("POST", CONVERSATION + "/actions"),
        ("POST", CONVERSATION + "/turns/proposals"),
        ("POST", COACH_RUN + "/proposals"),
        ("POST", PROPOSALS + "/"),
        ("POST", PROPOSALS + "/stream"),
        ("POST", PROPOSALS + "/confirm"),
        ("POST", PROPOSALS + "/execute"),
        ("POST", PROPOSALS + f"/{VERSION}/confirm"),
        ("GET", PROPOSALS + f"/{VERSION}"),
        ("POST", PROPOSALS + "/../actions"),
        ("GET", "/api/v1/dependencies"),
        ("GET", COACH_RUN.replace(CONVERSATION, CONVERSATION[:-1])),
        ("GET", CONVERSATION + "/runs"),
        ("GET", CONVERSATION + "/runs/00000000-0000-0000-0000-000000000000"),
        ("GET", COACH_RUN[:-1] + "/stream"),
        ("POST", COACH_RUN[:-1] + "/cancel"),
        ("POST", COACH_RUN),
        ("POST", COACH_RUN + "/stream"),
        ("GET", COACH_RUN + "/cancel"),
        ("GET", COACH_RUN + "/steps"),
        ("GET", COACH_RUN + "/stream/"),
        ("POST", COACH_RUN + "/cancel/extra"),
    ],
)
async def test_denial_is_opaque(boundary, method, path):
    start, body = await invoke(boundary, method, path)
    boundary.app.assert_not_awaited()
    assert start["status"] == 404
    assert json.loads(body["body"]) == {
        "error": {
            "code": "NOT_FOUND",
            "message": "The requested resource was not found.",
            "request_id": dict(start["headers"])[b"x-request-id"].decode(),
        }
    }
    assert "secret-marker" not in repr((start, body))


@pytest.mark.parametrize(
    "extra",
    [
        {"raw_path": None},
        {"raw_path": b"/api/v1/%68ealth"},
        {"raw_path": b"/api%2fv1/health"},
        {"root_path": "/api"},
    ],
)
async def test_rejects_ambiguous_target(boundary, extra):
    start, _ = await invoke(boundary, **extra)
    assert start["status"] == 404
    boundary.app.assert_not_awaited()


@pytest.mark.parametrize(
    "extra",
    [
        {"raw_path": (CONVERSATION + "/%70roposals").encode()},
        {"raw_path": (CONVERSATION + "%2Fproposals").encode()},
        {"root_path": "/api"},
    ],
)
async def test_proposals_rejects_rewritten_targets(boundary, extra):
    start, _ = await invoke(boundary, "POST", PROPOSALS, **extra)
    assert start["status"] == 404
    boundary.app.assert_not_awaited()


@pytest.mark.parametrize("key", ["WORKSPACE_ID", "LEGACY_VERSION_ID"])
@pytest.mark.parametrize("value", [None, "invalid", "00000000-0000-0000-0000-000000000000"])
async def test_invalid_config_disables_legacy_run(boundary, monkeypatch, key, value):
    name = "AGENTHUB_COACH_" + key
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    app = CoachBoundary(boundary.app)
    path = RUN.replace(WORKSPACE if key == "WORKSPACE_ID" else VERSION, value or "")
    start, _ = await invoke(app, "POST", path)
    assert start["status"] == 404
    app.app.assert_not_awaited()


async def test_existing_request_id_is_preserved(boundary):
    start, body = await invoke(boundary, path="/docs", state={"request_id": "existing"})
    assert json.loads(body["body"])["error"]["request_id"] == "existing"
    assert b"x-request-id" not in dict(start["headers"])


async def test_websocket_never_reaches_app(boundary):
    assert await invoke(boundary, type="websocket") == [{"type": "websocket.close", "code": 1008}]
    start, body = await invoke(
        boundary, type="websocket", extensions={"websocket.http.response": {}}
    )
    assert start["type"] == "websocket.http.response.start"
    assert start["status"] == 404
    assert body["type"] == "websocket.http.response.body"
    assert json.loads(body["body"])["error"]["code"] == "NOT_FOUND"
    boundary.app.assert_not_awaited()


async def test_lifespan_is_preserved(boundary):
    await boundary({"type": "lifespan"}, AsyncMock(), AsyncMock())
    boundary.app.assert_awaited_once()
