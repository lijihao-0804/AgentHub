from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis import asyncio as redis_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.api.routes.agent_runs import router as agent_runs_router
from apps.api.routes.agent_templates import router as agent_templates_router
from apps.api.routes.agents import router as agents_router
from apps.api.routes.approvals import router as approvals_router
from apps.api.routes.artifacts import router as artifacts_router
from apps.api.routes.auth import router as auth_router
from apps.api.routes.citation_qa import router as citation_qa_router
from apps.api.routes.evaluation import router as evaluation_router
from apps.api.routes.evaluation_v2 import v2_router as evaluation_v2_router
from apps.api.routes.feedback import router as feedback_router
from apps.api.routes.handoffs import router as handoffs_router
from apps.api.routes.knowledge import router as knowledge_router
from apps.api.routes.mcp_connections import router as mcp_connections_router
from apps.api.routes.observability import router as observability_router
from apps.api.routes.product_control_plane import router as product_control_plane_router
from apps.api.routes.runs import router as runs_router
from apps.api.routes.support import router as support_router
from apps.api.routes.tenancy import router as tenancy_router
from apps.api.routes.threads import router as threads_router
from apps.api.routes.wiki import router as wiki_router
from packages.agent_runtime.adapters.langgraph import configure_windows_asyncio_policy
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.core.errors.handlers import install_error_handlers
from packages.core.http.admission import InProcessAdmissionController
from packages.core.http.request_id import RequestIdMiddleware
from packages.core.logging.json_logging import configure_logging
from packages.knowledge.composition import (
    close_production_retrieval_components,
    warm_retrieval_components,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    configure_logging(settings.log_level)
    app.state.db_engine = None
    app.state.db_session_factory = None
    app.state.redis = None

    if not settings.testing:
        app.state.db_engine, app.state.db_session_factory = create_database(
            settings.database_url, settings=settings
        )
        app.state.redis = redis_asyncio.from_url(settings.redis_url, decode_responses=True)

    warm_task: asyncio.Task[None] | None = None
    if settings.knowledge_warm_models_on_start and not settings.testing:
        # In a thread, and not awaited: loading the models takes about half a
        # minute, and nothing else this process serves should wait behind it.
        # What must not wait is the first `search_knowledge` call, which has
        # only 30 seconds of its own before the run gives up on the tool.
        warm_task = asyncio.create_task(asyncio.to_thread(warm_retrieval_components, settings))

    try:
        yield
    finally:
        if warm_task is not None and not warm_task.done():
            # Shutting down mid-load is legitimate; do not let the task outlive
            # the components it is warming.
            warm_task.cancel()
        close_production_retrieval_components()
        if app.state.db_engine is not None:
            await app.state.db_engine.dispose()
        if app.state.redis is not None:
            await app.state.redis.aclose()


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_windows_asyncio_policy()
    app_settings = settings or get_settings()
    app = FastAPI(
        title="AgentHub API",
        version="0.1.0",
        description="Enterprise Agent Runtime & Control Plane",
        lifespan=lifespan,
    )
    app.state.settings = app_settings
    app.state.db_engine = None
    app.state.db_session_factory = None
    app.state.redis = None
    app.state.run_admission_controller = (
        InProcessAdmissionController(
            max_inflight=app_settings.run_admission_max_inflight,
            max_queue_depth=app_settings.run_admission_max_queue_depth,
            queue_timeout_ms=app_settings.run_admission_queue_timeout_ms,
            retry_after_seconds=app_settings.run_admission_retry_after_seconds,
        )
        if app_settings.run_admission_enabled
        else None
    )
    app.add_middleware(
        RequestIdMiddleware,
        request_id_header=app_settings.request_id_header,
    )
    install_error_handlers(app)
    app.include_router(auth_router)
    app.include_router(agents_router)
    app.include_router(agent_templates_router)
    app.include_router(agent_runs_router)
    app.include_router(approvals_router)
    app.include_router(artifacts_router)
    app.include_router(citation_qa_router)
    app.include_router(evaluation_router)
    app.include_router(evaluation_v2_router)
    app.include_router(feedback_router)
    app.include_router(handoffs_router)
    app.include_router(knowledge_router)
    app.include_router(mcp_connections_router)
    app.include_router(observability_router)
    app.include_router(product_control_plane_router)
    app.include_router(runs_router)
    app.include_router(support_router)
    app.include_router(tenancy_router)
    app.include_router(threads_router)
    app.include_router(wiki_router)

    @app.get("/api/v1/health", tags=["system"])
    async def health(request: Request) -> dict[str, str]:
        return {"status": "ok", "service": "agenthub-api", "request_id": request.state.request_id}

    @app.get("/api/v1/ready", tags=["system"])
    async def ready(request: Request):
        postgres = await probe_postgres(request.app, app_settings)
        payload = {
            "status": "ready" if postgres == "healthy" else "not_ready",
            "dependencies": {"postgres": postgres},
            "request_id": request.state.request_id,
        }
        if postgres != "healthy":
            return JSONResponse(status_code=503, content=payload)
        return payload

    @app.get("/api/v1/dependencies", tags=["system"])
    async def dependencies(request: Request) -> dict[str, Any]:
        statuses = await probe_dependencies(request.app, app_settings)
        return {"dependencies": statuses, "request_id": request.state.request_id}

    return app


async def probe_postgres(app: FastAPI, settings: Settings) -> str:
    engine: AsyncEngine | None = app.state.db_engine
    if engine is None:
        return "degraded"
    try:
        async with asyncio.timeout(settings.ready_timeout_ms / 1000):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        return "healthy"
    except Exception:
        logger.warning("dependency_probe_failed", extra={"dependency": "postgres"}, exc_info=True)
        return "degraded"


async def probe_redis(app: FastAPI, settings: Settings) -> str:
    client = app.state.redis
    if client is None:
        return "disabled" if settings.testing else "degraded"
    try:
        async with asyncio.timeout(settings.ready_timeout_ms / 1000):
            await client.ping()
        return "healthy"
    except Exception:
        logger.warning("dependency_probe_failed", extra={"dependency": "redis"}, exc_info=True)
        return "degraded"


async def probe_qdrant(settings: Settings) -> str:
    try:
        async with httpx.AsyncClient(
            timeout=settings.ready_timeout_ms / 1000, trust_env=False
        ) as client:
            response = await client.get(f"{settings.qdrant_url.rstrip('/')}/healthz")
            response.raise_for_status()
        return "healthy"
    except Exception:
        return "degraded"


async def probe_dependencies(app: FastAPI, settings: Settings) -> dict[str, str]:
    postgres, redis, qdrant = await asyncio.gather(
        probe_postgres(app, settings),
        probe_redis(app, settings),
        probe_qdrant(settings),
    )
    return {
        "postgres": postgres,
        "redis": redis,
        "qdrant": qdrant,
        "langfuse": "disabled" if not settings.langfuse_enabled else "degraded",
    }
