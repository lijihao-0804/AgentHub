"""Opt-in combined Docker regression. RAG_LOCAL_MINILM selects a local 384d snapshot."""

import asyncio
import os
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.knowledge.adapters.fakes import (
    DeterministicFakeDenseEmbedder,
    DeterministicFakeSparseEncoder,
)
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.adapters.sparse import BM25, BgeM3SparseEncoder
from packages.knowledge.contracts import RetrievalQuery, RetrievalStrategy, VectorRecord
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.retrieval import HybridKnowledgeRetriever
from packages.knowledge.snapshots import _content_hash
from packages.knowledge.vector_gc import collect_page
from tests.integration.test_rag01_qdrant import server  # noqa: F401
from tests.integration.test_rag05_gc_postgres import database  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.getenv("AGENTHUB_RAG01_DOCKER") != "1" or os.getenv("AGENTHUB_RAG05_DOCKER") != "1",
    reason="requires both disposable Docker fixtures",
)


async def seed(factory, tables, index, dense, sparse):
    ws, kb, sid = uuid4(), uuid4(), uuid4()
    scope = dict(workspace_id=ws, knowledge_base_id=kb)
    pairs = sorted((uuid4(), uuid4()) for _ in range(1025))
    digest = _content_hash(kb, pairs)
    docs, items, revs, chunks, records = [], [], [], [], []
    texts = [f"卫星轨道 orbit {i}" for i in range(32)]
    vectors = dense.embed_documents(texts)
    lexical = sparse.encode_documents(texts)
    for i, (doc, rev) in enumerate(pairs):
        name = "A_B%指南" if i % 2 == 0 else "AxB指南"
        docs.append(dict(**scope, id=doc, name=name))
        ids = dict(**scope, document_id=doc, document_revision_id=rev)
        items.append(dict(**ids, snapshot_id=sid))
        revs.append(dict(**scope, id=rev, document_id=doc))
        chunk = uuid4().hex * 2
        j = i % len(texts)
        chunks.append(dict(**ids, id=uuid4(), chunk_id=chunk, locator={}, ordinal=0, text=texts[j]))
        payload = {k: str(v) for k, v in ids.items()}
        records.append(
            VectorRecord(
                deterministic_point_id(chunk),
                chunk,
                vectors[j],
                lexical[j],
                dict(**payload, chunk_id=chunk, document_title=name),
            )
        )
    async with factory.begin() as session:
        await session.execute(
            tables["knowledge_snapshots"]
            .insert()
            .values(**scope, id=sid, content_hash=digest, snapshot_schema_version=1)
        )
        for table, rows in (
            ("documents", docs),
            ("document_revisions", revs),
            ("knowledge_snapshot_items", items),
            ("document_chunks", chunks),
        ):
            await session.execute(tables[table].insert(), rows)
    for start in range(0, len(records), 128):
        index.upsert(records[start : start + 128])
    return (
        SimpleNamespace(workspace_id=str(ws), permissions={"knowledge_run"}),
        RetrievalQuery(
            "卫星轨道 orbit 0",
            str(kb),
            str(sid),
            strategy=RetrievalStrategy.HYBRID,
            expected_snapshot_hash=digest,
            final_top_k=10,
        ),
        {r.chunk_id: r.payload["document_title"] for r in records},
    )


@pytest.mark.asyncio
async def test_parallel_frozen_search(database, server, monkeypatch):  # noqa: F811
    local = os.getenv("RAG_LOCAL_MINILM")
    if local:
        assert Path(local).is_absolute() and Path(local, "model.safetensors").is_file()
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        dense = BgeM3DenseEmbedder(model_name=local, expected_dimension=384, device="cpu")
        sparse = BgeM3SparseEncoder(model_name=local, bm25=BM25())
    else:
        dense = DeterministicFakeDenseEmbedder(16)
        sparse = DeterministicFakeSparseEncoder()
    index = QdrantVectorIndex(
        url="", client=server[0], collection_name=uuid4().hex, dense_vector_size=dense.dimension
    )
    index.ensure_collection()
    engine = create_async_engine(database[0], connect_args={"command_timeout": 20})
    factory = async_sessionmaker(engine)
    try:
        reader = HybridKnowledgeRetriever(
            session_factory=factory,
            dense_embedder=dense,
            sparse_encoder=sparse,
            reranker=None,
            vector_index=index,
        )
        scopes = [await seed(factory, database[1].tables, index, dense, sparse) for _ in range(2)]
        with pytest.raises(AgentHubError, match="snapshot"):
            await reader.retrieve(scopes[0][0], scopes[1][1])

        async def run(i):
            ctx, q, allowed = scopes[i % 2]
            if i % 4 >= 2:
                q = replace(q, document_title="a_b%")
            start = time.perf_counter()
            first = await reader.retrieve(ctx, q)
            middle = time.perf_counter()
            seen = tuple(x.chunk_id for x in first)
            second = await reader.retrieve(ctx, replace(q, excluded_chunk_ids=seen))
            elapsed = (middle - start, time.perf_counter() - middle)
            assert len(first) == len(second) == 10
            assert len({x.chunk_id for x in first + second}) == 20
            for x in first + second:
                assert x.chunk_id in allowed
                if q.document_title:
                    assert allowed[x.chunk_id] == "A_B%指南"
            return elapsed

        await run(0)
        for concurrency in (1, 8):
            durations = []
            start = time.perf_counter()
            for batch in range(0, 24, concurrency):
                for pair in await asyncio.gather(*(run(batch + i) for i in range(concurrency))):
                    durations.extend(pair)
            seconds = time.perf_counter() - start
            durations.sort()
            print(
                f"dimension={dense.dimension} concurrency={concurrency} {48 / seconds:.2f} QPS "
                f"call p50={durations[23] * 1000:.1f} p95={durations[45] * 1000:.1f} ms"
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_gc_writer_and_point_reassignment(database, server, monkeypatch):  # noqa: F811
    client, index = server
    engine = create_async_engine(database[0], connect_args={"command_timeout": 20})
    factory = async_sessionmaker(engine)
    ws = uuid4()
    from tests.integration.test_rag01_qdrant import _record

    def point():
        chunk = uuid4().hex * 2
        return replace(
            _record(
                chunk,
                str(uuid4()),
                1.0,
                workspace_id=str(ws),
                knowledge_base_id=str(uuid4()),
                document_id=str(uuid4()),
            ),
            point_id=deterministic_point_id(chunk),
        )

    records = [point() for _ in range(64)]
    index.upsert(records)
    try:
        async with factory.begin() as session:
            await session.execute(text("INSERT INTO workspaces(id) VALUES (:id)"), {"id": ws})
        preview = await collect_page(factory, index, ws)
        assert preview.candidates == 64
        async with factory.begin() as writer:
            await writer.execute(text("LOCK TABLE agent_versions IN ROW EXCLUSIVE MODE"))
            blocked = await collect_page(factory, index, ws, approval=preview.digest)
            assert blocked.status == "apply_disabled" and blocked.submitted == 0
        assert len(client.retrieve(index.collection_name, ids=[r.point_id for r in records])) == 64
        victim = records[0]
        original = index.delete_gc_points

        def reassign(workspace, points):
            index.upsert(
                [replace(victim, payload={**victim.payload, "workspace_id": str(uuid4())})]
            )
            original(workspace, points)

        monkeypatch.setattr(index, "delete_gc_points", reassign)
        # Exercise the adapter's conditional selector on these disposable
        # points independently of the now read-only collector.
        index.delete_gc_points(ws, index.gc_page(ws).points)
        remaining = client.retrieve(index.collection_name, ids=[r.point_id for r in records])
        assert [r.id for r in remaining] == [victim.point_id]
        assert (await collect_page(factory, index, ws, approval=preview.digest)).status == "stale"
    finally:
        await engine.dispose()
