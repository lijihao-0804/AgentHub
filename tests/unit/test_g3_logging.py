import io
import json
import logging
from contextlib import contextmanager

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.errors.handlers import install_error_handlers
from packages.core.http.request_id import RequestIdMiddleware
from packages.core.logging.json_logging import JsonFormatter
from packages.observability.safe import ProductionTraceSink

MARKER = "g3-private-business-482"


@contextmanager
def capture_json(name):
    logger = logging.getLogger(name)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    previous = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        yield logger, stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous[0])
        logger.propagate = previous[1]
        handler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", [False, True])
async def test_factory_hides_binds_without_connecting(workspace):
    engine, _ = create_database("postgresql+asyncpg://localhost/test", workspace_rls=workspace)
    try:
        assert engine.sync_engine.hide_parameters is True
    finally:
        await engine.dispose()


def test_real_sqlalchemy_failure_and_chained_error():
    # Deliberately leave parameters visible on this independent engine to
    # verify the logging boundary even for exceptions from foreign engines.
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn, capture_json("g3.database") as (logger, stream):
            conn.execute(text("create table sample (v text unique)"))
            stmt = text("insert into sample values (:v)")
            conn.execute(stmt, {"v": MARKER})
            try:
                conn.execute(stmt, {"v": MARKER})
            except IntegrityError as error:
                assert MARKER in str(error)
                logger.warning("agent_prepare_database_failed", exc_info=True)
                try:
                    raise AgentHubError("DB_CONFLICT", MARKER) from error
                except AgentHubError:
                    logger.exception("failed %s", error, extra={"run_id": "run-23"})
        assert MARKER not in stream.getvalue()
        db, wrapped = map(json.loads, stream.getvalue().splitlines())
        assert db["exception"] == "IntegrityError"
        assert db["error_code"] == IntegrityError.code
        assert db["message"] == "agent_prepare_database_failed"
        assert wrapped["exception"] == "AgentHubError"
        assert wrapped["error_code"] == "DB_CONFLICT"
        assert wrapped["run_id"] == "run-23"
    finally:
        engine.dispose()


def test_messages_arguments_and_nested_extras_are_never_rendered():
    class Trap:
        def __str__(self):
            raise AssertionError("unexpected formatting")

    details = {
        "items": ({MARKER: MARKER, "text": MARKER, "ordinary": MARKER},),
        "error_code": "TOOL_FAILED",
        "nested": {"content": MARKER, "object": Trap()},
    }
    details["details"] = details
    with capture_json("g3.args") as (logger, stream):
        logger.info(
            MARKER, extra={"details": details, MARKER: MARKER, "request_id": "sk-g3synthetic123456"}
        )
        logger.error("%s %s", MARKER, Trap())
        logger.warning("%(data)s", {"data": MARKER})
        logger.error(Trap(), extra={"exception": MARKER, "error_code": MARKER})
    assert MARKER not in stream.getvalue()
    rows = list(map(json.loads, stream.getvalue().splitlines()))
    assert "sk-g3synthetic123456" not in stream.getvalue()
    assert len(rows) == 4
    assert rows[0]["details"]["error_code"] == "TOOL_FAILED"


@pytest.mark.asyncio
async def test_production_trace_final_json():
    with capture_json("agenthub.observability") as (_, stream):
        span = await ProductionTraceSink().start_span(
            "model.generate",
            {
                "run_id": "run-23",
                "details": {"items": [{"body": MARKER}]},
                "user_input": MARKER,
            },
        )
        await span.end(
            status="error",
            failure_code="MODEL_FAILED",
            attributes={"result": MARKER, "output_tokens": 42},
        )
        span = await ProductionTraceSink().start_span(MARKER)
        await span.end(status=MARKER, failure_code=MARKER)
    assert MARKER not in stream.getvalue()
    trace, other = [json.loads(line)["trace_span"] for line in stream.getvalue().splitlines()]
    assert trace["span"] == "model.generate"
    assert trace["run_id"] == "run-23"
    assert trace["failure_code"] == "MODEL_FAILED"
    assert trace["output_tokens"] == 42
    assert "latency_ms" in other


@pytest.mark.asyncio
async def test_unhandled_request_keeps_correlation_after_middleware_reset():
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    install_error_handlers(app)

    @app.get("/")
    async def fail():
        raise RuntimeError(MARKER)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    with capture_json("packages.core.errors.handlers") as (_, stream):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                "/", headers={"X-Request-ID": "req-12", "X-Trace-ID": "trace-34"}
            )
    assert response.status_code == 500
    assert MARKER not in stream.getvalue() + response.text
    row = json.loads(stream.getvalue())
    assert row["exception"] == "RuntimeError"
    assert row["error_code"] == response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert row["request_id"] == response.json()["error"]["request_id"] == "req-12"
    assert row["trace_id"] == "trace-34"
