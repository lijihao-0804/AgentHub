"""Run the production factories without resolving credentials or loading an embedding model."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from apps import agent_run_composition as composition
from apps.worker.tasks import evaluation
from packages.artifacts.recorder import ToolResultArtifactRecorder
from packages.core.config.settings import Settings
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.knowledge.composition import RetrievalComponents


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,memory,history,expected",
    [
        ("local", True, True, (True, True)),
        ("local", False, True, (False, True)),
        ("local", True, False, (True, False)),
        ("openai-compatible", True, True, (False, False)),
    ],
)
async def test_factories_share_safe_context_bindings(
    tmp_path, monkeypatch, provider, memory, history, expected
):
    root = tmp_path / "isolated"
    settings = Settings(
        _env_file=None,
        testing=True,
        environment="test",
        blob_root=str(root),
        knowledge_embedding_provider=provider,
        memory_semantic_enabled=memory,
        thread_history_semantic_enabled=history,
    )
    # Never load a model. Production should only pass this local adapter to
    # the private memory and thread-history selectors under the matching switches.
    components = RetrievalComponents(
        dense=BgeM3DenseEmbedder(), sparse=object(), reranker=object(), index=object()
    )
    for module in (composition, evaluation):
        monkeypatch.setattr(module, "production_retrieval_components", lambda _: components)
        monkeypatch.setattr(module, "LangGraphCheckpointAdapter", lambda _: object())
    # An explicit application with no tokenizer must not inherit the process default.
    monkeypatch.setattr(
        "packages.agent_runtime.runtime_service.get_settings",
        lambda: pytest.fail("unexpected global runtime configuration"),
    )
    factory = MagicMock()
    worker = (await evaluation._build_driver(settings, factory)).runtime_driver.agent_run_service
    api = composition.build_agent_run_service(settings, factory, memory_writer=object())
    for runtime in (api, worker):
        assert (
            runtime.memory_selector._semantic_scorer is not None,
            runtime.thread_context_provider._semantic_scorer is not None,
        ) == expected
        assert isinstance(runtime.artifact_recorder, ToolResultArtifactRecorder)
        assert runtime.tool_artifact_store.root == root
    assert worker.memory_writer is None
    assert worker.terminal_observer is None
    factory.reset_mock()
    await worker.memory_selector.touch(workspace_id=uuid4(), memory_ids=(uuid4(),))
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,suffix,action",
    [
        ("POST", "", "create_draft"),
        ("PATCH", "/{id}", "update_draft"),
        ("POST", "/{id}/publish", "publish"),
        ("POST", "/{id}/preflight", "preflight"),
    ],
)
async def test_publish_routes_use_application_configuration(monkeypatch, method, suffix, action):
    from fastapi import FastAPI, HTTPException
    from httpx import ASGITransport, AsyncClient

    from apps.api.routes import agents

    app = FastAPI()
    app.state.settings = Settings(_env_file=None, testing=True, environment="test")
    app.include_router(agents.router)
    app.dependency_overrides[agents.get_workspace_context] = object
    app.dependency_overrides[agents.get_db_session] = object

    async def verify_settings(self, *args, **kwargs):
        assert self.settings is app.state.settings
        raise HTTPException(status_code=409, detail="app settings verified")

    monkeypatch.setattr(agents.AgentPublishService, action, verify_settings)
    path = f"/api/v1/workspaces/{uuid4()}/agents" + suffix.format(id=uuid4())
    payload = {"name": "test", "system_prompt": "safe", "model_profile_id": str(uuid4())}
    if action == "publish":
        payload = {"expected_resolved_spec_hash": "a" * 64}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, json=payload)
    assert response.status_code == 409
    assert response.json()["detail"] == "app settings verified"


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt_snapshot", [False, True])
async def test_worker_only_loads_judge_from_hashed_snapshot(monkeypatch, corrupt_snapshot):
    from packages.evaluation.reproducibility import experiment_spec_hash

    manifest = {"source": "frozen"}
    spec = {"evaluator_manifest": manifest}
    run = SimpleNamespace(
        workspace_id=uuid4(), experiment_id=uuid4(), experiment_spec_hash=experiment_spec_hash(spec)
    )
    experiment = SimpleNamespace(
        evaluator_manifest={"source": "edited"},
        spec_json=spec,
    )
    if corrupt_snapshot:
        spec["evaluator_manifest"] = {"source": "changed snapshot"}
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalar = AsyncMock(side_effect=[run, experiment])
    inspect_manifest = MagicMock(return_value=None)
    monkeypatch.setattr(evaluation, "judge_ensemble_from_manifest", inspect_manifest)
    monkeypatch.setattr(evaluation, "judge_profile_from_manifest", lambda _: None)
    assert await evaluation._build_judge(object(), factory, uuid4()) is None
    if corrupt_snapshot:
        inspect_manifest.assert_not_called()
    else:
        inspect_manifest.assert_called_once_with(manifest)
