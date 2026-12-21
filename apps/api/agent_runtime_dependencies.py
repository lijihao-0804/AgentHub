"""Production composition for AgentRun execution dependencies."""

from __future__ import annotations

from fastapi import FastAPI, Request

from apps.agent_run_composition import QuotaRunService, build_agent_run_service
from packages.agent_runtime.runtime import AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.memory.queue import CeleryMemoryWriteQueue
from packages.model_gateway.gateway import QuotaGatewayFactory
from packages.model_gateway.quota import WorkspaceModelQuota, WorkspaceQuotas


def get_production_agent_run_service(request: Request) -> AgentRunService:
    app: FastAPI = request.app
    factory = getattr(app.state, "db_session_factory", None)
    if factory is None:
        raise AgentHubError("DATABASE_NOT_CONFIGURED", "Database access is not configured.", 503)
    quota = getattr(app.state, "workspace_model_quota", None)
    if getattr(
        getattr(app.state, "settings", None), "workspace_quotas", None
    ) is not None and not isinstance(quota, WorkspaceQuotas):
        raise QuotaError()
    service = getattr(app.state, "agent_run_service", None)
    if service is None:
        from apps.worker.celery_app import create_celery_app

        settings = app.state.settings
        service = build_agent_run_service(
            settings,
            factory,
            memory_writer=CeleryMemoryWriteQueue(create_celery_app(settings)),
            **({"quotas": quota} if isinstance(quota, WorkspaceQuotas) else {}),
        )
    if isinstance(quota, WorkspaceQuotas):
        if not isinstance(service, QuotaRunService) or service.quotas is not quota:
            raise QuotaError()
    elif quota is not None:
        if not isinstance(quota, WorkspaceModelQuota):
            raise QuotaError()
        gateway_factory = getattr(service, "model_gateway_factory", None)
        if isinstance(gateway_factory, QuotaGatewayFactory):
            if gateway_factory.quota is not quota:
                raise QuotaError()
        elif callable(gateway_factory):
            service.model_gateway_factory = QuotaGatewayFactory(gateway_factory, quota)
        else:
            raise QuotaError()
    app.state.agent_run_service = service
    return service


__all__ = ["get_production_agent_run_service"]
