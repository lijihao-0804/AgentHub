from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import RetrievalConfigRequest
from packages.agent_runtime.publish import (
    AgentPublishService,
    _resolved_spec,
    _validate_retrieval_config,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge import composition
from packages.knowledge.adapters.sparse import BM25, BgeM3SparseEncoder
from packages.tools.builtins.search_knowledge import search_knowledge
from packages.tools.errors import ToolHandlerError
from packages.tools.runtime import PublishedToolResolver
from tests.unit.test_agent_publish import _agent, _profile, _snapshot
from tests.unit.test_search_knowledge_agentic import _setup


def settings(**overrides):
    values = dict(
        testing=True,
        knowledge_embedding_provider="openai_compatible",
        knowledge_embedding_model="synthetic-api-dense",
        knowledge_embedding_api_key="synthetic",
        knowledge_embedding_api_base_url="https://example.invalid",
        knowledge_reranker_provider="local",
        knowledge_sparse_mode="bm25",
        knowledge_bm25_k1=2.0,
        knowledge_bm25_b=0.5,
        knowledge_bm25_avgdl=128.0,
    )
    return Settings(_env_file=None, **(values | overrides))


def resolved(agent, deployment, *, bound=True):
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    return _resolved_spec(
        agent=agent,
        model=((profile,), {profile.id: "offline"}),
        snapshots=(_snapshot(),) if bound else (),
        tools=(),
        settings=deployment,
    )


@pytest.fixture
def api_reader(monkeypatch):
    monkeypatch.setattr(composition, "_components_cache", {})
    monkeypatch.setattr(composition, "QdrantVectorIndex", SimpleNamespace)
    components = composition.production_retrieval_components(settings())
    try:
        yield SimpleNamespace(components=components)
    finally:
        components.dense.close()


def test_legacy_api_dense_does_not_imply_sparse_tokenizer(api_reader):
    legacy = {"embedding_model": "synthetic-api-dense"}
    check = composition.retrieval_model_identity_mismatches
    assert check(legacy, api_reader) == ()
    assert check({"embedding_model": "other"}, api_reader)
    assert legacy == {"embedding_model": "synthetic-api-dense"}


@pytest.mark.asyncio
async def test_latest_publication_and_pinned_tool_share_injected_sparse_settings(api_reader):
    ctx, tool, factory, reader, _, _ = _setup()
    agent = _agent(knowledge_binding_mode="LATEST")
    service = AgentPublishService(settings=settings())
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    service._resolve_model = AsyncMock(return_value=((profile,), {profile.id: "offline"}))
    service._resolve_knowledge = AsyncMock(
        return_value=({"binding_mode": "LATEST", "knowledge_base_id": "synthetic"},)
    )
    service._resolve_wiki_binding = AsyncMock(return_value=None)
    service._resolve_tools = AsyncMock(return_value=())
    spec, digest = await service._resolve_draft_spec(None, ctx.workspace_context, agent)
    refs, config = PublishedToolResolver._retrieval_binding(spec["retrieval"], tool.snapshot_refs)
    assert config["knowledge_binding_mode"] == "PINNED"
    assert config["bm25_avgdl"] == 128
    reader.components = api_reader.components
    result = await search_knowledge(
        ctx,
        replace(tool, retrieval_config=config, snapshot_refs=refs),
        {"query": "test"},
        factory,
        retriever=reader,
    )
    assert result["results"]
    assert spec["retrieval"]["knowledge_binding_mode"] == "LATEST"
    assert canonical_json_hash(spec) == digest


def test_partial_profile_is_not_treated_as_legacy(api_reader):
    frozen = resolved(_agent(), settings())["retrieval"]
    for key in ("sparse_mode", "sparse_model", "bm25_b", "bm25_avgdl", "bm25_k1"):
        partial = dict(frozen)
        del partial[key]
        assert composition.retrieval_model_identity_mismatches(partial, api_reader)


def test_frozen_bm25_round_trip_and_inactive_parameters():
    agent = _agent()
    spec = resolved(agent, settings())
    frozen = spec["retrieval"]
    assert frozen["sparse_model"] == "BAAI/bge-m3"
    assert frozen["embedding_model"] == "synthetic-api-dense"
    assert frozen["sparse_mode"] == "bm25"
    assert (frozen["bm25_k1"], frozen["bm25_b"], frozen["bm25_avgdl"]) == (2, 0.5, 128)
    draft = {k: v for k, v in frozen.items() if not k.startswith("knowledge_")}
    request = RetrievalConfigRequest.model_validate(draft).model_dump(
        exclude_none=True, mode="json"
    )
    assert _validate_retrieval_config(request, settings=settings()) == draft
    for key, other in (("k1", 1.0), ("b", 0), ("avgdl", 256)):
        changed = settings(**{"knowledge_bm25_" + key: other})
        assert canonical_json_hash(resolved(agent, changed)) != canonical_json_hash(spec)
        with pytest.raises(AgentHubError):
            _validate_retrieval_config(request, settings=changed)
    log = settings(knowledge_sparse_mode="log_tf")
    plain = resolved(agent, log)["retrieval"]
    assert plain["sparse_mode"] == "log_tf"
    assert not any(k.startswith("bm25_") for k in plain)
    with pytest.raises(AgentHubError):
        _validate_retrieval_config({"bm25_b": 0.5}, settings=log)
    assert "sparse_mode" not in resolved(agent, log, bound=False)["retrieval"]


@pytest.mark.parametrize("bad", [True, "2", 0, float("nan"), float("inf")])
def test_invalid_bm25_parameters_rejected_at_both_boundaries(bad):
    with pytest.raises(ValidationError):
        RetrievalConfigRequest(bm25_k1=bad)
    with pytest.raises(AgentHubError):
        _validate_retrieval_config({"bm25_k1": bad}, settings=settings(knowledge_bm25_k1=1))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"bm25": None},
        {"bm25": BM25(1, 0.5, 128)},
        {"bm25": BM25(2, 0, 128)},
        {"bm25": BM25(2, 0.5, 256)},
        {"model_name": "other", "bm25": BM25(2, 0.5, 128)},
    ],
)
async def test_sparse_drift_rejected_before_database_or_inference(api_reader, change):
    ctx, tool, _, _, _, _ = _setup()
    frozen = resolved(_agent(), settings())["retrieval"]
    _, config = PublishedToolResolver._retrieval_binding(frozen, tool.snapshot_refs)
    assert composition.retrieval_model_identity_mismatches(config, api_reader) == ()
    api_reader.components = replace(api_reader.components, sparse=BgeM3SparseEncoder(**change))
    factory = Mock(side_effect=AssertionError("unexpected database access"))
    with pytest.raises(ToolHandlerError) as error:
        await search_knowledge(
            ctx,
            replace(tool, retrieval_config=config),
            {"query": "test"},
            factory,
            retriever=api_reader,
        )
    assert error.value.code == "KNOWLEDGE_MODEL_IDENTITY_DRIFT"
    factory.assert_not_called()
