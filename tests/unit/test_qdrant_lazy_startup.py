"""Exercise the SDK lifetime without a Qdrant server or a model."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from qdrant_client import QdrantClient, models

from packages.core.config.settings import Settings
from packages.knowledge.adapters import qdrant
from packages.knowledge.contracts import (
    KnowledgeProviderError,
    SparseEncoding,
    VectorRecord,
    VectorScope,
)
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_gc import VectorIdentity

URL = "https://qdrant.invalid:6333"
SCOPE = VectorScope("workspace", "kb", ("revision",))
SPARSE = SparseEncoding((1,), (0.5,))


def _index(**kwargs):
    return qdrant.QdrantVectorIndex(url=URL, collection_name="docs", dense_vector_size=2, **kwargs)


def _search(index):
    return index.dense_search((1.0, 0.0), scope=SCOPE, limit=2)


@pytest.fixture
def factory(monkeypatch):
    client = Mock(spec=QdrantClient)
    client.query_points.return_value = SimpleNamespace(points=[])
    build = Mock(return_value=client)
    monkeypatch.setattr(qdrant, "QdrantClient", build)
    return build


def test_no_work_validation_and_shutdown_never_open_a_client(factory):
    index = _index()
    index.upsert(())
    assert index.dense_search((1, 0), scope=SCOPE, limit=0) == ()
    assert index.sparse_search(SPARSE, scope=VectorScope("w", "k", ()), limit=1) == ()
    with pytest.raises(KnowledgeProviderError, match="dense vector"):
        index.dense_search((1,), scope=SCOPE, limit=1)
    with pytest.raises(ValueError):
        index.delete_gc_points(uuid4(), ())
    index.close()
    index.close()
    with pytest.raises(KnowledgeProviderError) as error:
        _search(index)
    assert error.value.code == "QDRANT_UNAVAILABLE"
    factory.assert_not_called()


def test_first_use_preserves_exact_sdk_options_and_reuses_client(factory):
    settings = Settings(
        _env_file=None, testing=True, qdrant_url=URL, knowledge_qdrant_timeout_seconds=0.5
    )
    index = qdrant.QdrantVectorIndex(
        url=settings.qdrant_url,
        collection_name="docs",
        dense_vector_size=2,
        timeout_seconds=settings.knowledge_qdrant_timeout_seconds,
    )
    factory.assert_not_called()
    assert _search(index) == ()
    assert index.sparse_search(SPARSE, scope=SCOPE, limit=1) == ()
    factory.assert_called_once_with(url=URL, timeout=0.5)
    assert factory.return_value.query_points.call_count == 2
    index.close()
    index.close()
    factory.return_value.close.assert_called_once_with()
    with pytest.raises(KnowledgeProviderError):
        _search(index)
    assert factory.call_count == 1


def test_injected_client_is_used_and_closed_even_when_falsey(factory):
    class Client:
        close = Mock()
        query_points = Mock(return_value=SimpleNamespace(points=[]))

        def __bool__(self):
            return False

    client = Client()
    index = _index(client=client)
    assert _search(index) == ()
    index.close()
    index.close()
    client.close.assert_called_once_with()
    factory.assert_not_called()


def test_constructor_failure_is_safe_and_retried_on_next_use_only(factory):
    factory.side_effect = [TimeoutError("private diagnostic"), factory.return_value]
    index = _index()
    with pytest.raises(KnowledgeProviderError) as error:
        index.ensure_collection()
    assert error.value.code == "QDRANT_UNAVAILABLE"
    assert "private diagnostic" not in str(error.value)
    factory.assert_called_once_with(url=URL, timeout=10.0)
    assert _search(index) == ()
    assert factory.call_count == 2
    index.close()


def test_parallel_first_use_builds_once_and_does_not_serialize_queries(factory):
    workers = 4
    starting = Barrier(workers)
    querying = Barrier(workers)

    def query(*args, **kwargs):
        querying.wait(timeout=5)
        return SimpleNamespace(points=[])

    factory.return_value.query_points.side_effect = query
    index = _index()

    def search():
        starting.wait(timeout=5)
        return _search(index)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(search) for _ in range(workers)]
        assert [job.result(timeout=6) for job in jobs] == [()] * workers
    factory.assert_called_once_with(url=URL, timeout=10.0)
    index.close()


@pytest.mark.parametrize("block_at", ["construction", "query"])
def test_shutdown_waits_for_inflight_work_and_does_not_reopen(factory, block_at):
    entered, release, closing = Event(), Event(), Event()
    client = factory.return_value

    def pause():
        entered.set()
        assert release.wait(timeout=5)
        client.close.assert_not_called()

    def build(**kwargs):
        if block_at == "construction":
            pause()
        return client

    def query(*args, **kwargs):
        if block_at == "query":
            pause()
        client.close.assert_not_called()
        return SimpleNamespace(points=[])

    factory.side_effect = build
    client.query_points.side_effect = query
    index = _index()

    def shutdown():
        closing.set()
        index.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        job = pool.submit(_search, index)
        try:
            assert entered.wait(timeout=5)
            shutdown_job = pool.submit(shutdown)
            assert closing.wait(timeout=5)
            assert not shutdown_job.done()
        finally:
            release.set()
        assert job.result(timeout=5) == ()
        shutdown_job.result(timeout=5)
    client.close.assert_called_once_with()
    with pytest.raises(KnowledgeProviderError):
        _search(index)
    assert factory.call_count == 1


def test_initialization_failure_precedes_dispatch_and_ambiguous_delete_is_not_retried(factory):
    workspace = uuid4()
    chunk = uuid4().hex + uuid4().hex
    point = VectorIdentity(
        str(workspace),
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
        chunk,
        deterministic_point_id(chunk),
    )
    factory.side_effect = [TimeoutError(), factory.return_value]
    factory.return_value.delete.side_effect = TimeoutError()
    index = _index()
    with pytest.raises(KnowledgeProviderError) as error:
        index.delete_gc_points(workspace, (point,))
    assert error.value.code == "QDRANT_UNAVAILABLE"
    factory.return_value.delete.assert_not_called()
    with pytest.raises(KnowledgeProviderError) as error:
        index.delete_gc_points(workspace, (point,))
    assert error.value.code == "UNKNOWN_OUTCOME"
    factory.return_value.delete.assert_called_once()
    index.close()


def test_first_write_reuses_client_for_subsequent_reads(factory):
    factory.return_value.upsert.return_value.status = models.UpdateStatus.COMPLETED
    index = _index()
    factory.assert_not_called()
    index.upsert((VectorRecord(str(uuid4()), "chunk", (1.0, 0.0), SPARSE, {}),))
    assert _search(index) == ()
    factory.assert_called_once_with(url=URL, timeout=10.0)
    factory.return_value.upsert.assert_called_once()
    index.close()
