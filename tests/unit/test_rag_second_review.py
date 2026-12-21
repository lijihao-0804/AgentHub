from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from qdrant_client import QdrantClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from apps.worker.tasks import knowledge as worker
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge import composition
from packages.knowledge.adapters.fakes import DeterministicFakeDenseEmbedder
from packages.knowledge.adapters.office import OFFICE_MEDIA_TYPES
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.contextual_rewrite import contextual_query
from packages.knowledge.contracts import VectorScope
from packages.knowledge.multihop_strategies import round_robin_rerank
from packages.knowledge.parser import DocumentParseError
from packages.knowledge.retrieval import HybridKnowledgeRetriever
from packages.knowledge.snapshots import _content_hash
from packages.tools.builtins.search_knowledge import _snapshot_queries, search_knowledge
from tests.unit.test_rag06_parsing import package, parser
from tests.unit.test_rag07_sparse import Tokenizer
from tests.unit.test_search_knowledge_agentic import _evidence, _setup


@pytest.mark.asyncio
async def test_worker_bm25_ingest_and_query_share_scoped_collection(monkeypatch):
    settings = Settings(testing=True, knowledge_sparse_mode="bm25")
    monkeypatch.setattr(composition, "_components_cache", {})
    client = QdrantClient(":memory:")
    monkeypatch.setattr(
        composition, "QdrantVectorIndex", lambda **kw: QdrantVectorIndex(client=client, **kw)
    )
    components = worker._production_indexing_components(settings)
    components.sparse._tokenizer = Tokenizer()
    claim = SimpleNamespace(
        workspace_id=uuid4(),
        knowledge_base_id=uuid4(),
        document_revision_id=uuid4(),
        document_title="Synthetic",
        id=uuid4(),
        lease_token="lease",
        stage="INDEXING",
    )
    chunks = [
        SimpleNamespace(
            document_id=claim.id,
            document_revision_id=claim.document_revision_id,
            text=text,
            chunk_id=uuid4().hex * 2,
            locator={"page": 1},
        )
        for text in ("1 2 2 2 2", "1")
    ]
    monkeypatch.setattr(worker, "_load_chunks", AsyncMock(return_value=chunks))
    monkeypatch.setattr(worker, "finalize_ingestion_ready", AsyncMock(return_value=True))
    try:
        await worker._index_claim(
            async_sessionmaker(),
            claim,
            dense=DeterministicFakeDenseEmbedder(settings.knowledge_dense_vector_size),
            sparse=components.sparse,
            index=components.index,
            guard=AsyncMock(),
            cache_enabled=False,
        )
        reader = composition.production_retrieval_components(settings)
        assert "__bm25_" in reader.index.collection_name
        scope = VectorScope(
            str(claim.workspace_id),
            str(claim.knowledge_base_id),
            (str(claim.document_revision_id),),
        )
        query = reader.sparse.encode_query("1")
        hits = reader.index.sparse_search(query, scope=scope, limit=2)
        assert hits[0].score > hits[1].score
        assert hits[0].payload["chunk_id"] == chunks[1].chunk_id
        assert hits[0].payload["document_title"] == claim.document_title
        foreign = replace(scope, document_revision_ids=(str(uuid4()),))
        assert not reader.index.sparse_search(query, scope=foreign, limit=2)
    finally:
        client.close()


@pytest.mark.asyncio
async def test_failed_sparse_branch_logs_stage_without_query(caplog):
    ctx, tool, factory, _, _, _ = _setup()
    async with factory() as session:
        query = (await _snapshot_queries(session, ctx, tool, text="synthetic-private", limit=2))[0]
    index = Mock()
    index.dense_search.return_value = ()
    reader = HybridKnowledgeRetriever(
        session_factory=factory,
        dense_embedder=Mock(),
        sparse_encoder=Mock(),
        reranker=Mock(),
        vector_index=index,
    )
    reader._snapshot_scope = AsyncMock(return_value=(uuid4(), uuid4(), (str(uuid4()),)))
    reader.sparse_encoder.encode_query.side_effect = RuntimeError(query.text)
    with pytest.raises(AgentHubError) as error:
        await reader.retrieve_with_trace(ctx.workspace_context, query)
    assert error.value.code == "KNOWLEDGE_INDEX_UNAVAILABLE"
    index.dense_search.assert_called_once()
    reader.reranker.rerank.assert_not_called()
    assert query.text not in caplog.text
    assert [r.stage for r in caplog.records if r.msg == "knowledge_retrieval_failed"] == ["sparse"]


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["onyx_v1", None])
async def test_filtered_search_retains_bounded_delivery_profile(selector):
    ctx, tool, factory, reader, kb, _ = _setup()
    config = dict(tool.retrieval_config, final_top_k=2, context_budget_bytes=8000)
    if selector:
        config["evidence_set_selector"] = selector
    else:
        config["evidence_projection"] = "compact_v1"
    reader.retrieve_with_trace = AsyncMock(wraps=reader.retrieve_with_trace)
    result = await search_knowledge(
        ctx,
        replace(tool, retrieval_config=config),
        {"query": "refund", "knowledge_base_id": kb, "document_title": "Refund"},
        factory,
        retriever=reader,
    )
    assert [item["chunk_id"] for item in result["results"]] == ["c1"]
    query = reader.retrieve_with_trace.await_args.args[1]
    assert query.document_title == "Refund"
    assert query.evidence_projection == config.get("evidence_projection")


@pytest.mark.asyncio
async def test_pinned_membership_drift_rejected_before_filtered_recall():
    ctx, tool, factory, _, kb, _ = _setup()
    doc, rev = uuid4(), uuid4()
    digest = _content_hash(UUID(kb), [(doc, rev)])
    snapshot = SimpleNamespace(
        id=tool.snapshot_refs[0]["snapshot_id"],
        knowledge_base_id=UUID(kb),
        snapshot_schema_version=1,
        content_hash=digest,
    )
    tool = replace(tool, snapshot_refs=({"snapshot_id": snapshot.id, "snapshot_hash": digest},))
    session = AsyncMock()
    session.scalar.return_value = snapshot
    (query,) = await _snapshot_queries(session, ctx, tool, text="refund", limit=2)
    query = replace(query, document_title="Refund")
    session.scalars.return_value = [rev]
    session.execute.return_value = [(doc, rev, True), (uuid4(), uuid4(), False)]
    reader = HybridKnowledgeRetriever(
        session_factory=factory,
        dense_embedder=None,
        sparse_encoder=None,
        reranker=None,
        vector_index=None,
    )
    with pytest.raises(AgentHubError, match="snapshot"):
        await reader._snapshot_scope(session, ctx.workspace_context, query)
    session.execute.return_value = [(doc, rev, False)]
    assert (await reader._snapshot_scope(session, ctx.workspace_context, query))[2] == ()


def test_shared_first_hit_does_not_cost_second_hop_its_turn():
    pool = tuple(_evidence(key, key, key, 1) for key in ("shared", "left", "right"))
    reranker = SimpleNamespace(rerank=lambda q, _: (3, 2, 1) if q == "a" else (3, 1, 2))
    rows = round_robin_rerank(reranker, ("a", "b"), pool, limit=2)
    assert [item.chunk_id for item in rows] == ["shared", "right"]


@pytest.mark.asyncio
async def test_word_next_page_sections_obey_page_cap():
    content = package(
        {
            "word/document.xml": "<document><body><p><pPr><sectPr/></pPr><t>A</t></p>"
            '<p><t>B</t></p><sectPr><type val="nextPage"/></sectPr></body></document>'
        }
    )
    with pytest.raises(DocumentParseError) as exc:
        await parser(office_enabled=True).parse(content, media_type=OFFICE_MEDIA_TYPES[".docx"])
    assert exc.value.code == "RESOURCE_LIMIT_EXCEEDED"


def test_contextual_query_does_not_reuse_unrelated_demonstrative_clause():
    assert contextual_query("What is the service that Acme offers?", "service", ["Orion"]) is None
