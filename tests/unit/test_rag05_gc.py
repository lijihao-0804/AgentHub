import asyncio
import json
from dataclasses import asdict, replace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.ext.asyncio import async_sessionmaker

from apps.worker.tasks import vector_gc as worker
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.contracts import KnowledgeProviderError
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_gc import PAGE_SIZE, VectorIdentity, VectorPage


def identity(workspace):
    chunk = uuid4().hex + uuid4().hex
    return VectorIdentity(
        str(workspace),
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
        chunk,
        deterministic_point_id(chunk),
    )


def test_worker_opt_in(monkeypatch):
    workspace = str(uuid4())
    task = worker.gc_knowledge_vectors.run
    monkeypatch.setattr(worker, "get_settings", Mock(side_effect=AssertionError))
    monkeypatch.delenv("AGENTHUB_VECTOR_GC", raising=False)
    assert task(workspace)["status"] == "disabled"
    monkeypatch.setenv("AGENTHUB_VECTOR_GC", json.dumps({workspace: "dry_run"}))
    assert task(str(uuid4()))["status"] == "disabled"
    assert task(workspace, approval="a" * 64)["status"] == "denied"
    monkeypatch.setenv("AGENTHUB_VECTOR_GC", json.dumps({workspace: "a" * 64}))
    assert task(workspace, approval="b" * 64)["status"] == "denied"
    with pytest.raises(ValueError):
        task(workspace, offset=-1)
    assert worker.gc_knowledge_vectors.acks_late is False


def test_worker_does_not_apply_policy_implicitly(monkeypatch):
    workspace = str(uuid4())
    monkeypatch.setenv("AGENTHUB_VECTOR_GC", json.dumps({workspace: "a" * 64}))
    monkeypatch.setattr(worker, "get_settings", lambda: Mock(workspace_rls_enabled=False))
    monkeypatch.setattr(worker, "_claim_preview", Mock(return_value=True))
    index = Mock(spec=QdrantVectorIndex, collection_name="docs")
    dispatch = Mock()
    monkeypatch.setattr(worker.gc_knowledge_vectors, "apply_async", dispatch)
    index.gc_page.return_value = VectorPage(0, (), 123)
    monkeypatch.setattr(worker, "production_retrieval_components", lambda _: Mock(index=index))
    monkeypatch.setattr(
        worker, "run_in_worker_runtime", lambda fn, settings: asyncio.run(fn(async_sessionmaker()))
    )
    report = worker.gc_knowledge_vectors.run(workspace, offset=77)
    assert report["status"] == "dry_run" and report["next_offset"] == 123
    dispatch.assert_called_once_with(
        args=(workspace,), kwargs={"offset": 123}, countdown=5, expires=3600
    )
    index.gc_page.assert_called_once_with(UUID(workspace), 77)
    index.delete_gc_points.assert_not_called()


def test_local_qdrant_conditional_delete_and_pagination():
    client = QdrantClient(":memory:")
    index = QdrantVectorIndex(url="", collection_name="docs", dense_vector_size=2, client=client)
    workspace = uuid4()
    points = [identity(workspace) for _ in range(PAGE_SIZE + 1)]
    foreign = identity(uuid4())
    malformed = replace(identity(workspace), chunk_id="bad")
    dense, sparse = index._expected_vectors(2)
    client.create_collection("docs", vectors_config=dense, sparse_vectors_config=sparse)

    def write(p):
        payload = asdict(p)
        client.upsert(
            "docs",
            [
                models.PointStruct(
                    id=payload.pop("point_id"), vector={"dense": [1.0, 0.0]}, payload=payload
                )
            ],
        )

    try:
        for p in [*points, foreign, malformed]:
            write(p)
        first = index.gc_page(workspace)
        assert first.scanned == PAGE_SIZE and first.next_offset
        last = index.gc_page(workspace, first.next_offset)
        assert last.next_offset is None and set(first.points + last.points) == set(points)
        with pytest.raises(ValueError):
            index.delete_gc_points(workspace, (foreign,))
        with pytest.raises(ValueError):
            index.delete_gc_points(workspace, ())
        write(replace(points[1], workspace_id=foreign.workspace_id))
        write(replace(points[2], document_revision_id=points[0].document_revision_id))
        index.delete_gc_points(workspace, tuple(points[:3]))
        index.delete_gc_points(workspace, tuple(points[:3]))
        assert client.count("docs").count == len(points) + 1
        assert not client.retrieve("docs", [points[0].point_id])
    finally:
        client.close()


@pytest.mark.parametrize("failure", [True, False])
def test_ambiguous_delete_is_not_retried(failure):
    client = Mock()
    if failure:
        client.delete.side_effect = TimeoutError("private")
    else:
        client.delete.return_value.status = models.UpdateStatus.ACKNOWLEDGED
    index = QdrantVectorIndex(url="", collection_name="docs", dense_vector_size=2, client=client)
    workspace = uuid4()
    with pytest.raises(KnowledgeProviderError) as error:
        index.delete_gc_points(workspace, (identity(workspace),))
    assert error.value.code == "UNKNOWN_OUTCOME"
    client.delete.assert_called_once()
