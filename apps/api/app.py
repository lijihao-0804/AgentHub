from __future__ import annotations

import asyncio
import logging
import os
import secrets
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis import asyncio as redis_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.api.coach_connections import CoachConnections
from apps.api.error_handlers import install_error_handlers
from apps.api.observability import install_observability
from apps.api.receipt_connectors import configure_receipt_connectors
from apps.api.routes.agent_runs import router as agent_runs_router
from apps.api.routes.agent_templates import router as agent_templates_router
from apps.api.routes.agents import router as agents_router
from apps.api.routes.approvals import router as approvals_router
from apps.api.routes.artifacts import router as artifacts_router
from apps.api.routes.auth import router as auth_router
from apps.api.routes.blind_reviews import router as blind_reviews_router
from apps.api.routes.citation_qa import router as citation_qa_router
from apps.api.routes.coach import router as coach_router
from apps.api.routes.coach_intent_plan import router as coach_intent_router
from apps.api.routes.coach_recovery import router as coach_recovery_router
from apps.api.routes.coach_runs import router as coach_runs_router
from apps.api.routes.evaluation import router as evaluation_router
from apps.api.routes.evaluation_v2 import v2_router as evaluation_v2_router
from apps.api.routes.external_evaluation import router as external_evaluation_router
from apps.api.routes.feedback import router as feedback_router
from apps.api.routes.handoffs import router as handoffs_router
from apps.api.routes.judge_calibration import router as judge_calibration_router
from apps.api.routes.knowledge import router as knowledge_router
from apps.api.routes.mcp_connections import router as mcp_connections_router
from apps.api.routes.observability import router as observability_router
from apps.api.routes.product_control_plane import router as product_control_plane_router
from apps.api.routes.runs import router as runs_router
from apps.api.routes.support import router as support_router
from apps.api.routes.tenancy import router as tenancy_router
from apps.api.routes.threads import router as threads_router
from apps.api.routes.voice import router as voice_router
from apps.api.routes.voice_evaluation import router as voice_evaluation_router
from apps.api.routes.wiki import router as wiki_router
from apps.api.worker_health import probe_queue
from packages.agent_runtime.adapters.langgraph import configure_windows_asyncio_policy
from packages.approvals.notifications import ApprovalWebhook
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.admission import InProcessAdmissionController
from packages.core.http.request_id import RequestIdMiddleware
from packages.core.logging.json_logging import configure_logging
from packages.knowledge.composition import (
    close_production_retrieval_components,
    warm_retrieval_components,
)
from packages.mcp.production import close_production_mcp_clients
from packages.model_gateway.adapters.common.transport import close_provider_http_pools
from packages.model_gateway.quota import WorkspaceQuotas
from packages.model_gateway.registry import warm_coach_sdk

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    if not settings.testing:
        settings.validate_service_keys()
        proactor = getattr(asyncio, "ProactorEventLoop", None)
        if proactor and isinstance(asyncio.get_running_loop(), proactor):
            raise RuntimeError(
                "Async checkpoint storage requires SelectorEventLoop on Windows. "
                "Start with python -m scripts.serve_api or --loop asyncio:SelectorEventLoop."
            )
    configure_receipt_connectors(app)
    configure_logging(settings.log_level)
    app.state.db_engine = None
    app.state.db_session_factory = None
    app.state.redis = None

    if not settings.testing:
        if app.state.dedicated_coach:
            # Finish offline imports before startup succeeds, before opening
            # resources or starting any other warmup threads.
            warm_coach_sdk()
        app.state.db_engine, app.state.db_session_factory = create_database(
            settings.database_url, settings=settings, workspace_rls=settings.workspace_rls_enabled
        )
        if settings.redis_url.strip():
            app.state.redis = redis_asyncio.from_url(settings.redis_url, decode_responses=True)

    warm_task: asyncio.Task[None] | None = None
    if settings.knowledge_warm_models_on_start and not settings.testing:
        # In a thread, and not awaited: loading the models takes about half a
        # minute, and nothing else this process serves should wait behind it.
        # What must not wait is the first `search_knowledge` call, which has
        # only 30 seconds of its own before the run gives up on the tool.
        warm_task = asyncio.create_task(asyncio.to_thread(warm_retrieval_components, settings))

    quotas = None
    try:
        if settings.workspace_quotas is not None:
            if app.state.redis is None:
                app.state.redis = redis_asyncio.from_url(settings.redis_url, decode_responses=True)
            quotas = WorkspaceQuotas(app.state.redis, settings)
            app.state.workspace_run_admission = quotas
            app.state.workspace_model_quota = quotas
        if settings.workspace_rls_enabled and not settings.testing:
            async with app.state.db_session_factory() as session:
                await session.execute(text("SELECT 1"))
        if settings.mcp_receipt_workspaces and app.state.db_session_factory is not None:
            from packages.mcp.receipts import McpReceiptConnector

            reader = McpReceiptConnector(app.state.db_session_factory, settings=settings)
            configure_receipt_connectors(
                app, mcp_readers={ws: reader for ws in settings.mcp_receipt_workspaces}
            )
        # Explicit opt-in on the dedicated service, never on generic API workers.
        connections = None
        if (
            app.state.dedicated_coach
            and not settings.testing
            and os.getenv("AGENTHUB_COACH_PRECONNECT_DEEPSEEK") == "1"
        ):
            connections = CoachConnections()
            connections.prepare()
        app.state.coach_connections = connections
        yield
    finally:
        if warm_task is not None and not warm_task.done():
            # Shutting down mid-load is legitimate; do not let the task outlive
            # the components it is warming.
            warm_task.cancel()
        try:
            connections = getattr(app.state, "coach_connections", None)
            if connections is not None:
                app.state.coach_connections = None
                await connections.close()
            if quotas is not None:
                await quotas.aclose()
                service = getattr(app.state, "agent_run_service", None)
                if getattr(service, "quotas", None) is quotas:
                    await service.stream_registry.aclose()
                    app.state.agent_run_service = None
                app.state.workspace_run_admission = None
                app.state.workspace_model_quota = None
            coach = getattr(app.state, "coach_run_service", None)
            if coach is not None:
                # The dedicated Coach runtime owns a separate registry, even
                # when workspace quotas are disabled. Flush before DB disposal.
                await coach.stream_registry.aclose()
                app.state.coach_run_service = None
            questions = getattr(app.state, "voice_questions", None)
            if questions is not None:
                questions.close()
            voice_provider = getattr(app.state, "voice_provider", None)
            if voice_provider is not None:
                await voice_provider.aclose()
                app.state.voice_provider = None
            close_production_retrieval_components()
            await close_production_mcp_clients()
            await close_provider_http_pools()
            if app.state.db_engine is not None:
                await app.state.db_engine.dispose()
        finally:
            if app.state.redis is not None:
                await app.state.redis.aclose()


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_windows_asyncio_policy()
    app_settings = settings or get_settings()
    ApprovalWebhook.from_settings(app_settings)
    app = FastAPI(
        title="AgentHub API",
        version="0.1.0",
        description="Enterprise Agent Runtime & Control Plane",
        lifespan=lifespan,
    )
    app.state.settings = app_settings
    if app_settings.workspace_rls_enabled:
        from apps.api.workspace_rls import install_workspace_rls

        install_workspace_rls(app)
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
    app.state.dedicated_coach = "AGENTHUB_COACH_TOKEN" in os.environ
    if app.state.dedicated_coach:
        from apps.api.coach_boundary import CoachBoundary

        app.add_middleware(CoachBoundary)
    from apps.api.response_headers import ResponseHeaders

    if app_settings.auth_allowed_origins and not app.state.dedicated_coach:
        from fastapi.middleware.cors import CORSMiddleware

        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(app_settings.auth_allowed_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "X-Request-ID",
                "Last-Event-ID",
            ],
            expose_headers=["X-Request-ID", "Retry-After"],
        )
    app.add_middleware(ResponseHeaders)
    install_observability(app, app_settings)
    install_error_handlers(app)
    app.include_router(auth_router)
    app.include_router(agents_router)
    app.include_router(agent_templates_router)
    app.include_router(agent_runs_router)
    app.include_router(approvals_router)
    app.include_router(artifacts_router)
    app.include_router(citation_qa_router)
    app.include_router(coach_router)
    app.include_router(coach_intent_router)
    app.include_router(coach_recovery_router)
    app.include_router(coach_runs_router)
    app.include_router(voice_router)
    app.include_router(voice_evaluation_router)
    app.include_router(evaluation_router)
    app.include_router(evaluation_v2_router)
    app.include_router(external_evaluation_router)
    app.include_router(judge_calibration_router)
    app.include_router(blind_reviews_router)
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
        secret = app_settings.dependencies_token
        expected = secret.get_secret_value().strip() if secret else ""
        headers = request.headers.getlist("authorization")
        if (
            not expected
            or len(headers) != 1
            or not secrets.compare_digest(headers[0].encode(), f"Bearer {expected}".encode())
        ):
            raise AgentHubError(
                "AUTHENTICATION_REQUIRED",
                "Authentication is required.",
                401,
                headers={"WWW-Authenticate": "Bearer"},
            )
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
        logger.warning("dependency_probe_failed", extra={"dependency": "postgres"})
        return "degraded"


async def probe_redis(app: FastAPI, settings: Settings) -> str:
    client = app.state.redis
    if not settings.redis_url.strip():
        return "disabled"
    if client is None:
        return "disabled" if settings.testing else "degraded"
    try:
        async with asyncio.timeout(settings.ready_timeout_ms / 1000):
            return "healthy" if await client.ping() is True else "degraded"
    except Exception:
        logger.warning("dependency_probe_failed", extra={"dependency": "redis"})
        return "degraded"


async def probe_qdrant(settings: Settings) -> str:
    if not settings.qdrant_url.strip():
        return "disabled"
    try:
        timeout = settings.ready_timeout_ms / 1000
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client,
        ):
            async with client.stream(
                "GET", f"{settings.qdrant_url.rstrip('/')}/readyz"
            ) as response:
                response.raise_for_status()
        return "healthy"
    except Exception:
        return "degraded"


async def probe_dependencies(app: FastAPI, settings: Settings) -> dict[str, str]:
    postgres, redis, qdrant, queue = await asyncio.gather(
        probe_postgres(app, settings),
        probe_redis(app, settings),
        probe_qdrant(settings),
        probe_queue(app.state.redis, settings),
    )
    return {
        "postgres": postgres,
        "redis": redis,
        "qdrant": qdrant,
        **queue,
        "langfuse": "disabled" if not settings.langfuse_enabled else "not_configured",
    }
