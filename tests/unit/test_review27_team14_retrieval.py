"""Review 27 team 14. Only synthetic fixtures, in-process storage and HTTP."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpcore
import httpx
import pytest
from qdrant_client import QdrantClient

from apps.worker.tasks import evaluation as worker
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import capture_auxiliary_model_calls
from packages.evaluation.execution.contracts import PreparedCaseExecution
from packages.knowledge import composition
from packages.knowledge.adapters import provider_http
from packages.knowledge.adapters.api_embeddings import OpenAICompatibleDenseEmbedder
from packages.knowledge.adapters.onyx_selection import (
    SectionSelectorError,
    promote_evidence,
    sections_from_evidence,
)
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.contracts import (
    KnowledgeProviderError,
    SparseEncoding,
    VectorRecord,
    VectorScope,
)
from packages.knowledge.onyx_retriever import OnyxSelectionKnowledgeRetriever
from packages.knowledge.retrieval import (
    HybridKnowledgeRetriever,
    RetrievalRanking,
    SessionScopedKnowledgeRetriever,
)
from tests.unit.test_onyx_selection_optin import (
    _context,
    _evidence,
    _FakeRetriever,
    _pool,
    _query,
)


def settings(**values):
    return Settings(_env_file=None, testing=True, **values)


def api_settings(**changes):
    return settings(
        **{
            "knowledge_embedding_provider": "openai_compatible",
            "knowledge_embedding_api_base_url": "https://docs.test/v1",
            "knowledge_embedding_api_key": "fixture",
            "knowledge_reranker_provider": "openai_compatible",
            "knowledge_reranker_api_base_url": "https://rank.test/v1",
            "knowledge_reranker_api_key": "fixture",
            **changes,
        }
    )


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(composition, "_components_cache", {})
    try:
        yield composition.production_retrieval_components
    finally:
        composition.close_production_retrieval_components()


def test_profile_identity_isolates_model_endpoint_dimension_and_mode(production):
    baseline = production(settings())
    assert baseline.index.collection_name == settings().knowledge_qdrant_collection
    api = production(api_settings())
    assert api.index.require_revision_coverage
    moved = production(api_settings(knowledge_embedding_api_base_url="https://other.test/v1"))
    assert api.dense.document_cache_fingerprint() != moved.dense.document_cache_fingerprint()
    profiles = [
        baseline,
        production(settings(knowledge_embedding_model="other")),
        production(settings(knowledge_dense_vector_size=768)),
        api,
        moved,
        production(api_settings(knowledge_sparse_mode="bm25")),
        production(settings(knowledge_sparse_mode="bm25")),
    ]
    assert len({item.index.collection_name for item in profiles}) == len(profiles)
    rotated = production(api_settings(knowledge_embedding_api_key="rotated"))
    assert rotated is not api
    assert rotated.index.collection_name == api.index.collection_name


def test_own_clients_close_and_reopen_with_cache(production):
    parts = production(api_settings())
    for part in [parts.dense, parts.reranker]:
        assert not part._client.trust_env and not part._client.follow_redirects
    composition.close_production_retrieval_components()
    assert parts.dense._client.is_closed and parts.reranker._client.is_closed
    composition.close_production_retrieval_components()
    assert not production(api_settings()).dense._client.is_closed


def test_close_continues_after_failure_without_double_closing(production):
    shared = Mock()
    index = Mock()
    index.close.side_effect = RuntimeError()
    final = Mock()
    item = composition.RetrievalComponents(shared, shared, final, index)
    composition._components_cache.update({(1,): item, (2,): item})
    composition.close_production_retrieval_components()
    for adapter in shared, index, final:
        adapter.close.assert_called_once_with()


def test_construction_rollback_closes_owned_dense_pool(production, monkeypatch):
    close = Mock()
    monkeypatch.setattr(composition.OpenAICompatibleDenseEmbedder, "close", close)
    with pytest.raises(ValueError):
        production(api_settings(knowledge_reranker_provider="unknown"))
    close.assert_called_once_with()
    assert not composition._components_cache


def test_guarded_connection_retains_origin_and_uses_approved_numeric_peer(monkeypatch):
    endpoint = provider_http.parse_provider_endpoint("http://127.0.0.1:8060/v1")
    backend = provider_http._PinnedBackend(endpoint, ("127.0.0.1/32",))
    peer = ("127.0.0.1", 8060)
    stream = Mock()
    stream.get_extra_info.return_value = peer
    connect = Mock(return_value=stream)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    monkeypatch.setattr(
        provider_http.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, "", peer)]
    )
    assert backend.connect_tcp(endpoint.host, endpoint.port) is stream
    assert connect.call_args.args[:2] == peer
    with pytest.raises(httpcore.ConnectError):
        provider_http._PinnedBackend(endpoint, ()).connect_tcp(endpoint.host, endpoint.port)
    connect.assert_called_once()


def test_redirects_stay_disabled_on_borrowed_offline_client():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "/next"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        adapter = OpenAICompatibleDenseEmbedder(
            base_url="https://docs.test/v1", model_name="demo", api_key="test", client=client
        )
        with pytest.raises(KnowledgeProviderError):
            adapter.embed_query("synthetic")
        adapter.close()
        assert not client.is_closed
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_unpriced", [True, False])
async def test_product_selector_falls_back_before_any_attempt(allow_unpriced):
    selector = composition.onyx_section_selector_from_settings(
        settings(
            knowledge_onyx_selector_base_url="https://selector.test/v1",
            knowledge_onyx_selector_api_key="fixture",
        )
    )
    context = _context().workspace_context
    with pytest.raises(SectionSelectorError, match="priced model gateway"):
        await selector.select_sections(context, "fixture", [])
    selector.select_sections = AsyncMock()
    wrapper = OnyxSelectionKnowledgeRetriever(_FakeRetriever(_pool()), selector)
    with capture_auxiliary_model_calls(allow_unpriced=allow_unpriced) as ledger:
        result = await wrapper.retrieve_with_trace(context, _query())
    selector.select_sections.assert_not_awaited()
    assert ledger.records == []
    assert result.evidence == _pool()[:5]
    assert result.trace.evidence_set.metadata["reason"] == (
        "selector_requires_priced_gateway" if allow_unpriced else "cost_budget_unpriced_selector"
    )


def test_section_uses_best_three_then_document_order_without_losing_evidence():
    pool = tuple(_evidence(str(i), "doc", ordinal=i, text=f"text {i}") for i in (92, 15, 47, 1, 2))
    sections = sections_from_evidence(pool)
    assert sections[0]["chunk_ids"] == ["15", "47", "92"]
    assert sections[0]["content"] == "text 15\n\ntext 47\n\ntext 92"
    assert promote_evidence(pool, sections, (0,)) == pool


@pytest.mark.asyncio
async def test_switched_index_requires_the_actual_snapshot_before_provider_dispatch():
    client = QdrantClient(":memory:")
    index = QdrantVectorIndex(
        url=":memory:",
        client=client,
        collection_name="test__bm25_profile",
        dense_vector_size=2,
        require_revision_coverage=True,
    )
    ws, kb = uuid4(), uuid4()
    scope = VectorScope(str(ws), str(kb), ("one", "two"))

    def record(rev, tenant):
        chunk = str(uuid4())
        return VectorRecord(
            chunk,
            chunk,
            (1.0, 0.0),
            SparseEncoding((1,), (1.0,)),
            {
                "workspace_id": tenant,
                "knowledge_base_id": str(kb),
                "chunk_id": chunk,
                "document_revision_id": rev,
            },
        )

    try:
        dense = Mock()
        reader = HybridKnowledgeRetriever(
            session_factory=lambda: nullcontext(None),
            dense_embedder=dense,
            sparse_encoder=Mock(),
            reranker=Mock(),
            vector_index=index,
        )
        reader._snapshot_scope = AsyncMock(return_value=(ws, kb, scope.document_revision_ids))
        vectors, sparse = index._expected_vectors(2)
        client.create_collection(
            index.collection_name, vectors_config=vectors, sparse_vectors_config=sparse
        )
        index.upsert([record("one", str(ws)), record("two", str(uuid4()))])
        with pytest.raises(AgentHubError) as exc:
            await reader.retrieve_with_trace(_context().workspace_context, _query())
        assert exc.value.code == "KNOWLEDGE_REINDEX_REQUIRED"
        dense.embed_query.assert_not_called()
        second = record("two", str(ws))
        index.upsert([second])
        index.validate_revision_coverage(replace(scope, excluded_chunk_ids=(second.chunk_id,)))
        assert len(index.dense_search((1.0, 0.0), scope=scope, limit=4)) == 2
    finally:
        index.close()


@pytest.mark.asyncio
async def test_rankings_frozen_through_worker_preparation_and_deferred_execution(monkeypatch):
    async def observe(self, *args):
        await asyncio.sleep(0)
        return self.rrf_k, self.min_rerank_score, self.superseded_rank_penalty

    monkeypatch.setattr(HybridKnowledgeRetriever, "retrieve_with_trace", observe)
    reader = SessionScopedKnowledgeRetriever(
        session_factory=Mock(),
        components=Mock(),
        ranking_provider=worker._retrieval_ranking.get,
        rrf_k=777,
        min_rerank_score=9,
        superseded_rank_penalty=8,
    )

    async def prepare(**kwargs):
        initial = await reader.retrieve_with_trace(None, None)

        async def execute():
            observed = await reader.retrieve_with_trace(None, None)
            assert observed == initial
            return observed

        return PreparedCaseExecution(None, execute)

    runner = worker.WorkerExperimentRunner(Mock(), driver=SimpleNamespace(prepare=prepare))
    profile = {"rrf_k": 21, "min_rerank_score": 0.35, "superseded_rank_penalty": 2}
    variants = [
        SimpleNamespace(variant_metadata=meta)
        for meta in (
            {"retrieval_ranking_v1": profile},
            {},
        )
    ]
    prepared = await asyncio.gather(
        *[runner._prepare_driver(run=Mock(), variant=variant, item=Mock()) for variant in variants]
    )
    profile["rrf_k"] = 900
    assert await asyncio.gather(*(item.execute() for item in prepared)) == [
        (21, 0.35, 2),
        (60, None, 0.0),
    ]
    assert worker._retrieval_ranking.get() == RetrievalRanking()


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"rrf_k": 3},
        None,
        {
            "rrf_k": True,
            "min_rerank_score": None,
            "superseded_rank_penalty": 0,
        },
    ],
)
def test_invalid_ranking_cannot_silently_inherit_worker_settings(bad):
    with pytest.raises(AgentHubError, match="Invalid frozen retrieval ranking"):
        RetrievalRanking.from_variant_metadata({"retrieval_ranking_v1": bad})
