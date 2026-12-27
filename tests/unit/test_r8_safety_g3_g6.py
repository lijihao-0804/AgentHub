import asyncio
import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import h11
import httpx
import pytest
from celery import signals
from fastapi import FastAPI
from uvicorn.protocols.http.h11_impl import RequestResponseCycle

from apps.api.error_handlers import install_error_handlers
from apps.api.routes import wiki
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.core.http.request_id import RequestIdMiddleware
from packages.core.logging.json_logging import configure_logging
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.wiki import service
from packages.wiki.compiler import GatewayWikiCompiler
from tests.unit import test_g6_model_service_errors as services
from tests.unit import test_knowledge_m3e_api as api
from tests.unit import test_wiki_answer as answer
from tests.unit import test_wiki_compiler as compiler

pytestmark = pytest.mark.asyncio
MARKER = "synthetic-business-918"


@pytest.fixture
def isolated_logs(monkeypatch):
    levels = {}
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        for key in ("handlers", "filters"):
            monkeypatch.setattr(logger, key, [])
        levels[logger] = logger.level
        logger.setLevel(logging.INFO)
        monkeypatch.setattr(logger, "propagate", name == "uvicorn.error")
    yield
    for logger, level in levels.items():
        logger.setLevel(level)


@pytest.mark.parametrize("signal", [signals.after_setup_logger, signals.after_setup_task_logger])
async def test_worker_handlers_keep_stream_and_drop_exception_text(signal):
    stream = io.StringIO()
    logger = logging.Logger("celery.task")
    logger.addHandler(logging.StreamHandler(stream))
    signal.send(sender=None, logger=logger)
    try:
        raise RuntimeError(MARKER)
    except RuntimeError:
        logger.exception("task failed %s", MARKER, extra={"task_id": "task-71"})
    assert MARKER not in stream.getvalue()
    row = json.loads(stream.getvalue())
    assert (row["task_id"], row["exception"]) == ("task-71", "RuntimeError")


async def test_uvicorn_reraised_exception_and_raw_path(isolated_logs, monkeypatch):
    stream = io.StringIO()
    monkeypatch.setattr("sys.stdout", stream)
    for name in ("uvicorn", "uvicorn.access"):
        logging.getLogger(name).addHandler(logging.StreamHandler(stream))
    configure_logging()
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    install_error_handlers(app)

    @app.get("/{item}")
    async def fail(item: str):
        raise RuntimeError(item)

    transport = Mock()
    cycle = RequestResponseCycle(
        scope=dict(
            type="http",
            path="/" + MARKER,
            method="GET",
            http_version="1.1",
            headers=[(b"x-request-id", b"req-71")],
            query_string=b"",
            client=None,
        ),
        conn=h11.Connection(h11.SERVER),
        transport=transport,
        flow=SimpleNamespace(write_paused=False),
        logger=logging.getLogger("uvicorn.error"),
        access_logger=logging.getLogger("uvicorn.access"),
        access_log=True,
        default_headers=[],
        message_event=asyncio.Event(),
        on_response=Mock(),
    )
    await cycle.run_asgi(app)
    wire = b"".join(call.args[0] for call in transport.write.call_args_list)
    assert b"INTERNAL_ERROR" in wire and MARKER.encode() not in wire
    assert MARKER not in stream.getvalue()
    rows = list(map(json.loads, stream.getvalue().splitlines()))
    assert any(
        r.get("request_id") == "req-71" and r.get("error_code") == "INTERNAL_ERROR" for r in rows
    )
    assert any(r["logger"] == "uvicorn.error" and r["exception"] == "RuntimeError" for r in rows)
    assert any(r["logger"] == "uvicorn.access" and r["status_code"] == 500 for r in rows)


@pytest.mark.parametrize(
    ("code", "status", "retry"),
    [
        ("RATE_LIMITED", 429, "1"),
        ("WORKSPACE_COST_LIMIT", 429, None),
        ("UNKNOWN_OUTCOME", 409, None),
        ("MODEL_PROVIDER_UNAVAILABLE", 503, None),
    ],
)
@pytest.mark.parametrize("wiki_route", [False, True])
async def test_query_wire_and_single_dispatch(
    isolated_logs, monkeypatch, wiki_route, code, status, retry
):
    error = (
        ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE, message=MARKER)
        if status == 503
        else ModelAttemptBudgetError(code, MARKER)
    )
    session = api._FakeSession(chunks=1)
    gateway = api._FakeModelGateway(error=error)
    if wiki_route:
        monkeypatch.setattr(wiki, "resolve_model_plan", AsyncMock(return_value=answer._plan()))
        response = await post_wiki(monkeypatch, gateway)
    else:
        response = await api._post(api._app(session, gateway), api._payload(session))
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert response.headers.get("retry-after") == retry
    assert MARKER not in response.text and len(gateway.requests) == 1


async def post_wiki(monkeypatch, gateway):
    app = FastAPI()
    app.include_router(wiki.router)
    install_error_handlers(app)
    context = answer._context()
    app.dependency_overrides[wiki.get_workspace_context] = lambda: context

    async def release_read_transaction():
        assert not gateway.requests

    session = SimpleNamespace(rollback=AsyncMock(side_effect=release_read_transaction))
    app.dependency_overrides[wiki.get_db_session] = lambda: session
    app.dependency_overrides[wiki.get_model_gateway] = lambda: gateway
    monkeypatch.setattr(
        "packages.wiki.query.query_wiki", AsyncMock(return_value=answer._retrieval())
    )
    prefix = wiki.router.prefix.format(workspace_id=context.workspace_id, knowledge_base_id=uuid4())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"{prefix}/compilations/{uuid4()}/query",
            json={
                "query": "retention?",
                "source_snapshot_id": str(uuid4()),
                "model_profile_id": str(uuid4()),
            },
        )
    assert session.rollback.await_count == len(gateway.requests)
    return response


async def test_disabled_wiki_profile_is_rejected_before_dispatch(monkeypatch):
    monkeypatch.setattr(
        service.SqlAlchemyModelGatewayRepository,
        "get_model_profile",
        AsyncMock(return_value=SimpleNamespace(enabled=False)),
    )
    gateway = api._FakeModelGateway()
    response = await post_wiki(monkeypatch, gateway)
    assert (response.status_code, response.json()["error"]["code"]) == (
        422,
        "MODEL_PROFILE_DISABLED",
    )
    assert not gateway.requests


async def extract(gateway):
    return await GatewayWikiCompiler(gateway, compiler._plan()).extract(
        compiler._context(), [compiler._chunk()]
    )


@pytest.mark.parametrize("invoke", [extract, services._wiki, services._conflicts])
@pytest.mark.parametrize(
    "error", [ModelAttemptBudgetError("UNKNOWN_OUTCOME", MARKER), QuotaError("UNKNOWN_OUTCOME")]
)
async def test_unknown_cannot_become_retryable(invoke, error):
    gateway = SimpleNamespace(generate_resolved=AsyncMock(side_effect=error))
    with pytest.raises(AgentHubError) as exc:
        await invoke(gateway)
    assert (exc.value.code, exc.value.status_code, exc.value.headers) == (
        "UNKNOWN_OUTCOME",
        409,
        None,
    )
    gateway.generate_resolved.assert_awaited_once()
