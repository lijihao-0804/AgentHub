"""In-process Coach execution with thread history but no shared actor memory."""

from fastapi import Request

from apps.agent_run_composition import QuotaRunService, build_agent_run_service
from apps.api.dependencies import get_db_session_factory
from packages.agent_runtime.runtime import AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.model_gateway.gateway import QuotaGatewayFactory
from packages.model_gateway.quota import WorkspaceModelQuota, WorkspaceQuotas


def get_coach_runtime(request: Request) -> AgentRunService:
    state = request.app.state
    settings = state.settings
    if settings.run_execution_in_worker:
        # The ordinary worker reconstructs a service with shared memory enabled.
        raise AgentHubError("COACH_WORKER_UNSUPPORTED", "Coach requires in-process execution.", 503)
    factory = get_db_session_factory(request)
    quota = getattr(state, "workspace_model_quota", None)
    if settings.workspace_quotas is not None and not isinstance(quota, WorkspaceQuotas):
        raise QuotaError()
    if quota is not None and not isinstance(quota, WorkspaceQuotas | WorkspaceModelQuota):
        raise QuotaError()

    service = getattr(state, "coach_run_service", None)
    if service is None:
        coach_settings = settings.model_copy(
            update={"memory_semantic_enabled": False, "thread_history_semantic_enabled": False}
        )
        service = build_agent_run_service(
            coach_settings,
            factory,
            memory_writer=None,
            quotas=quota if isinstance(quota, WorkspaceQuotas) else None,
        )
        service.memory_selector = None
        service.terminal_observer = None

    if isinstance(quota, WorkspaceQuotas):
        if not isinstance(service, QuotaRunService) or service.quotas is not quota:
            raise QuotaError()
    elif isinstance(quota, WorkspaceModelQuota):
        gateway = getattr(service, "model_gateway_factory", None)
        if isinstance(gateway, QuotaGatewayFactory):
            if gateway.quota is not quota:
                raise QuotaError()
        elif callable(gateway):
            service.model_gateway_factory = QuotaGatewayFactory(gateway, quota)
        else:
            raise QuotaError()
    state.coach_run_service = service
    return service
