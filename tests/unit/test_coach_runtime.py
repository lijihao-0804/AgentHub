from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Request

from apps import agent_run_composition as composition
from apps.api.coach_runtime import get_coach_runtime
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.knowledge.composition import RetrievalComponents
from packages.model_gateway.gateway import QuotaGatewayFactory
from packages.model_gateway.quota import WorkspaceModelQuota, WorkspaceQuotas


@pytest.fixture
def coach_request(monkeypatch):
    app = FastAPI()
    app.state.settings = Settings(_env_file=None, testing=True).model_copy(
        update={
            "knowledge_embedding_provider": "local",
            "memory_semantic_enabled": True,
            "thread_history_semantic_enabled": True,
            "run_execution_in_worker": False,
            "workspace_quotas": None,
            "workspace_rls_enabled": False,
        }
    )
    app.state.db_session_factory = MagicMock()
    components = RetrievalComponents(
        dense=BgeM3DenseEmbedder(), sparse=object(), reranker=object(), index=object()
    )
    monkeypatch.setattr(composition, "production_retrieval_components", lambda _: components)
    return Request({"type": "http", "app": app})


def test_coach_isolated_from_ordinary_runtime(coach_request):
    state = coach_request.app.state
    writer = SimpleNamespace(celery_app=object())
    ordinary = composition.build_agent_run_service(
        state.settings, state.db_session_factory, memory_writer=writer
    )
    state.agent_run_service = ordinary
    coach = get_coach_runtime(coach_request)
    assert get_coach_runtime(coach_request) is coach is state.coach_run_service
    assert coach is not ordinary
    assert coach.session_factory is state.db_session_factory
    assert coach.memory_selector is coach.memory_writer is coach.terminal_observer is None
    assert coach.thread_context_provider._semantic_scorer is None
    assert not coach.approval_service.settings.memory_semantic_enabled
    assert state.agent_run_service is ordinary
    assert ordinary.memory_writer is writer
    assert ordinary.terminal_observer is not None
    assert ordinary.memory_selector._semantic_scorer is not None
    assert ordinary.thread_context_provider._semantic_scorer is not None
    assert state.settings.thread_history_semantic_enabled and state.settings.memory_semantic_enabled
    state.db_session_factory.assert_not_called()


@pytest.mark.parametrize("cached", [False, True])
def test_worker_rejected_even_with_cache(coach_request, cached):
    state = coach_request.app.state
    if cached:
        get_coach_runtime(coach_request)
    state.settings = state.settings.model_copy(update={"run_execution_in_worker": True})
    with pytest.raises(AgentHubError) as error:
        get_coach_runtime(coach_request)
    assert error.value.status_code == 503
    assert error.value.code == "COACH_WORKER_UNSUPPORTED"


@pytest.mark.parametrize("kind", [WorkspaceModelQuota, WorkspaceQuotas])
def test_quota_bound_once_and_rechecked(coach_request, kind):
    state = coach_request.app.state
    quota = state.workspace_model_quota = MagicMock(spec=kind)
    service = get_coach_runtime(coach_request)
    if kind is WorkspaceQuotas:
        assert isinstance(service, composition.QuotaRunService)
        assert service.quotas is quota
    gateway = service.model_gateway_factory
    assert isinstance(gateway, QuotaGatewayFactory)
    assert gateway.quota is quota
    assert get_coach_runtime(coach_request).model_gateway_factory is gateway
    state.workspace_model_quota = MagicMock(spec=kind)
    with pytest.raises(QuotaError):
        get_coach_runtime(coach_request)


def test_missing_or_invalid_quota_fails_closed(coach_request):
    state = coach_request.app.state
    state.workspace_model_quota = object()
    with pytest.raises(QuotaError):
        get_coach_runtime(coach_request)
    state.workspace_model_quota = None
    get_coach_runtime(coach_request)
    state.settings = state.settings.model_copy(update={"workspace_quotas": (object(),)})
    with pytest.raises(QuotaError):
        get_coach_runtime(coach_request)
    state.workspace_model_quota = MagicMock(spec=WorkspaceQuotas)
    with pytest.raises(QuotaError):
        get_coach_runtime(coach_request)
