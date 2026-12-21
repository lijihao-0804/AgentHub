from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from qdrant_client import QdrantClient, models

from packages.knowledge.adapters import qdrant
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.contracts import KnowledgeProviderError, SparseEncoding, VectorScope


def _index(client):
    return QdrantVectorIndex(
        url="http://unused", collection_name="docs", dense_vector_size=2, client=client
    )


def _client(schema):
    client = Mock(spec=QdrantClient)
    vectors, sparse = QdrantVectorIndex._expected_vectors(2)
    params = SimpleNamespace(vectors=vectors, sparse_vectors=sparse)
    client.get_collection.return_value = SimpleNamespace(
        config=SimpleNamespace(params=params), payload_schema=schema
    )
    return client


@pytest.mark.parametrize("exists", [True, False])
def test_ensure_repairs_only_missing_indexes_once(exists):
    schema = {"workspace_id": SimpleNamespace(data_type="keyword")} if exists else {}
    client = _client(schema)
    client.collection_exists.side_effect = [exists, True]

    def create(*, collection_name, field_name, field_schema, wait):
        assert collection_name == "docs" and wait is True
        assert field_name not in schema and field_schema == models.PayloadSchemaType.KEYWORD
        schema[field_name] = SimpleNamespace(data_type=field_schema)

    client.create_payload_index.side_effect = create
    index = _index(client)
    index.ensure_collection()
    index.ensure_collection()
    assert client.create_collection.call_count == int(not exists)
    assert set(schema) == {
        "workspace_id",
        "knowledge_base_id",
        "document_revision_id",
        "document_title",
        "chunk_id",
    }


def test_incompatible_index_prevents_partial_mutation():
    client = _client({"chunk_id": SimpleNamespace(data_type="integer")})
    with pytest.raises(KnowledgeProviderError) as error:
        _index(client).ensure_collection()
    assert error.value.code == "QDRANT_SCHEMA_MISMATCH"
    client.create_payload_index.assert_not_called()
    client.delete_payload_index.assert_not_called()


def test_index_creation_errors_propagate():
    client = _client({})
    client.create_payload_index.side_effect = TimeoutError
    with pytest.raises(KnowledgeProviderError) as error:
        _index(client).ensure_collection()
    assert error.value.code == "QDRANT_UNAVAILABLE"


@pytest.mark.parametrize("using", ["dense", "sparse"])
def test_large_snapshot_global_top_k_and_scope(using):
    client = _client({})
    index = _index(client)
    size = qdrant._REVISION_BATCH_SIZE
    ids = tuple(str(i) for i in range(2 * size + 1))
    scope = VectorScope("ws", "kb", (*ids, "0"), ("seen",))
    batches = []

    def search(collection, *, query, using, query_filter, limit, with_payload, with_vectors):
        assert collection == "docs" and limit == 3 and with_payload and not with_vectors
        assert isinstance(query, models.SparseVector if using == "sparse" else list)
        filters = {condition.key: condition.match for condition in query_filter.must}
        assert filters["workspace_id"].value == "ws"
        assert filters["knowledge_base_id"].value == "kb"
        assert query_filter.must_not[0].key == "chunk_id"
        assert query_filter.must_not[0].match.any == ["seen"]
        batch = filters["document_revision_id"].any
        assert 0 < len(batch) <= size
        batches.append(batch)

        def point(key, score, **overrides):
            payload = dict(
                workspace_id="ws",
                knowledge_base_id="kb",
                document_revision_id=batch[0],
                chunk_id=key,
            )
            return SimpleNamespace(id=key, score=score, payload=payload | overrides)

        return SimpleNamespace(
            points=[
                [point("x", 0.1), point("bad", 1, workspace_id="other"), point("seen", 1)],
                [
                    point("y", 0.8),
                    point("bad2", 1, knowledge_base_id="other"),
                    point("bad3", 1, document_revision_id="0"),
                ],
                [point("x", 0.9), point("z", 0.9), point("a", 0.8)],
            ][len(batches) - 1]
        )

    client.query_points.side_effect = search
    method, query = (
        (index.dense_search, (1.0, 0.0))
        if using == "dense"
        else (index.sparse_search, SparseEncoding((1,), (1.0,)))
    )
    hits = method(query, scope=scope, limit=3)
    assert [(hit.point_id, hit.score) for hit in hits] == [("x", 0.9), ("z", 0.9), ("a", 0.8)]
    assert [revision for batch in batches for revision in batch] == list(ids)
    assert all(call.kwargs["using"] == using for call in client.query_points.call_args_list)


def test_empty_scope_and_late_failure_never_return_partial_results(monkeypatch):
    monkeypatch.setattr(qdrant, "_REVISION_BATCH_SIZE", 1)
    client = _client({})
    index = _index(client)
    assert index.dense_search((1.0, 0.0), scope=VectorScope("w", "k", ()), limit=1) == ()
    client.query_points.assert_not_called()
    client.query_points.side_effect = [SimpleNamespace(points=[]), TimeoutError]
    with pytest.raises(KnowledgeProviderError) as error:
        index.dense_search((1.0, 0.0), scope=VectorScope("w", "k", ("a", "b")), limit=1)
    assert error.value.code == "QDRANT_UNAVAILABLE"


def test_local_shards_match_unsharded_dense_and_sparse(monkeypatch):
    client = QdrantClient(":memory:")
    index = _index(client)
    try:
        vectors, sparse = index._expected_vectors(2)
        client.create_collection("docs", vectors_config=vectors, sparse_vectors_config=sparse)
        client.upsert(
            "docs",
            points=[
                models.PointStruct(
                    id=i,
                    vector={
                        "dense": [weight, 1.0],
                        "sparse": models.SparseVector(indices=[1], values=[weight]),
                    },
                    payload={
                        "workspace_id": "ws",
                        "knowledge_base_id": "kb",
                        "document_revision_id": revision,
                        "chunk_id": str(i),
                    },
                )
                for i, (revision, weight) in enumerate(
                    [("a", 2.0), ("b", 1.0), ("c", 3.0), ("b", 5.0), ("outside", 6.0)]
                )
            ],
        )
        scope = VectorScope("ws", "kb", ("a", "b", "c"), ("3",))
        for method, query in (
            (index.dense_search, (1.0, 0.0)),
            (index.sparse_search, SparseEncoding((1,), (1.0,))),
        ):
            expected = method(query, scope=scope, limit=2)
            assert [hit.point_id for hit in expected] == ["2", "0"]
            with monkeypatch.context() as patch:
                patch.setattr(qdrant, "_REVISION_BATCH_SIZE", 1)
                actual = method(query, scope=scope, limit=2)
            assert [hit.point_id for hit in actual] == ["2", "0"]
            assert [hit.score for hit in actual] == pytest.approx([hit.score for hit in expected])
    finally:
        index.close()


def test_create_conflict_before_visibility_retries_only_read(monkeypatch):
    from httpx import Headers
    from qdrant_client.http.exceptions import UnexpectedResponse

    client = _client({})
    client.collection_exists.return_value = False
    client.create_collection.side_effect = UnexpectedResponse(409, "conflict", b"", Headers())
    client.get_collection.side_effect = [
        UnexpectedResponse(404, "pending", b"", Headers()),
        UnexpectedResponse(500, "pending", b"", Headers()),
        client.get_collection.return_value,
    ]
    monkeypatch.setattr(qdrant.time, "sleep", lambda _: None)
    _index(client).ensure_collection()
    assert client.create_collection.call_count == 1
    assert client.get_collection.call_count == 3
    assert client.create_payload_index.call_count == 5
