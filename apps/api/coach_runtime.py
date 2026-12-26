"""In-process Coach execution with thread history but no shared actor memory."""

from dataclasses import replace

from fastapi import Request

from apps.agent_run_composition import QuotaRunService, build_agent_run_service
from apps.api.dependencies import get_db_session_factory
from packages.agent_runtime.runtime import AgentRunService
from packages.agent_runtime.turn_material import current_turn_material
from packages.agent_runtime.work_layer import ThreadConversation
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.core.project_material import PROJECT_REQUEST
from packages.model_gateway.gateway import QuotaGatewayFactory
from packages.model_gateway.quota import WorkspaceModelQuota, WorkspaceQuotas
from packages.threads.context import SqlAlchemyThreadContextProvider


class _CoachHistory(SqlAlchemyThreadContextProvider):
    """A source label only identifies material in its own signed request."""

    coach_only = True

    async def conversation(self, *, workspace_id, thread_id, before_run_id, max_turns):
        material = current_turn_material()
        if material is not None and material.project_source is not None:
            return ThreadConversation()
        history = await super().conversation(
            workspace_id=workspace_id,
            thread_id=thread_id,
            before_run_id=before_run_id,
            max_turns=max_turns,
        )
        return replace(
            history, turns=tuple(t for t in history.turns if t.user_input != PROJECT_REQUEST)
        )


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

    # A cached runtime can outlive the application lifespan that built it.
    # Never attach to another database or inherit the ordinary actor's memory.
    if (
        service is getattr(state, "agent_run_service", None)
        or service.session_factory is not factory
        or service.memory_selector is not None
        or service.memory_writer is not None
        or service.terminal_observer is not None
    ):
        raise AgentHubError("COACH_NOT_CONFIGURED", "Coach is unavailable.", 503)

    if type(service.thread_context_provider) is SqlAlchemyThreadContextProvider:
        service.thread_context_provider = _CoachHistory(factory)

    service.coach_only = True
    gateway = service.model_gateway_factory
    if isinstance(gateway, QuotaGatewayFactory) and gateway.quota is not quota:
        raise QuotaError()
    if isinstance(quota, WorkspaceQuotas):
        if (
            not isinstance(service, QuotaRunService)
            or service.quotas is not quota
            or not isinstance(gateway, QuotaGatewayFactory)
        ):
            raise QuotaError()
    elif isinstance(service, QuotaRunService):
        raise QuotaError()
    elif isinstance(quota, WorkspaceModelQuota) and not isinstance(gateway, QuotaGatewayFactory):
        if not callable(gateway):
            raise QuotaError()
        service.model_gateway_factory = QuotaGatewayFactory(gateway, quota)
    state.coach_run_service = service
    return service
