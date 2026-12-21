"""Set AGENTHUB_RAG01_DOCKER=1 to run against a new local-only container."""

import os
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from qdrant_client import QdrantClient, models

from packages.knowledge.adapters import qdrant
from packages.knowledge.contracts import SparseEncoding, VectorRecord, VectorScope

pytestmark = pytest.mark.skipif(
    os.getenv("AGENTHUB_RAG01_DOCKER") != "1", reason="requires opt-in local Docker"
)


def _docker(*args):
    host = (
        "npipe:////./pipe/dockerDesktopLinuxEngine"
        if sys.platform == "win32"
        else "unix:///var/run/docker.sock"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOCKER_")}
    return subprocess.check_output(
        ["docker", "--host", host, *args], text=True, env=env, timeout=45
    ).strip()


@pytest.fixture(scope="module")
def server():
    container = _docker(
        "run",
        "--detach",
        "--rm",
        "--pull=never",
        "--publish",
        "127.0.0.1::6333",
        "--env",
        "QDRANT__TELEMETRY_DISABLED=true",
        "qdrant/qdrant:v1.13.6",
    )
    try:
        address = _docker("port", container, "6333/tcp")
        host, port = address.rsplit(":", 1)
        assert host == "127.0.0.1"
        url = f"http://127.0.0.1:{int(port)}"
        client = QdrantClient(url=url, trust_env=False, timeout=3)
        index = qdrant.QdrantVectorIndex(
            url=url, collection_name="docs", dense_vector_size=2, client=client
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    client.get_collections()
                    break
                except Exception:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.25)
            index.ensure_collection()
            yield client, index
        finally:
            index.close()
    finally:
        _docker("rm", "--force", container)


def test_keyword_indexes_and_title_lookup(server):
    client, index = server
    index.ensure_collection()
    schema = client.get_collection("docs").payload_schema
    assert set(schema) == {
        "workspace_id",
        "knowledge_base_id",
        "document_revision_id",
        "document_title",
        "chunk_id",
    }
    assert all(field.data_type == models.PayloadSchemaType.KEYWORD for field in schema.values())
    index.upsert((_record("title", "title-rev", 1.0, document_title="Policy_100%.pdf"),))
    points, _ = client.scroll(
        "docs",
        scroll_filter=models.Filter(
            must=[
                models.FieldCondition(
                    key="document_title", match=models.MatchValue(value="Policy_100%.pdf")
                )
            ]
        ),
    )
    assert [point.payload["chunk_id"] for point in points] == ["title"]


def _record(chunk, revision, weight, **overrides):
    return VectorRecord(
        str(uuid4()),
        chunk,
        (weight, 1.0),
        SparseEncoding((1,), (weight,)),
        {
            "workspace_id": "ws",
            "knowledge_base_id": "kb",
            "document_revision_id": revision,
            "document_title": "Guide",
            "chunk_id": chunk,
            **overrides,
        },
    )


def test_snapshot_isolation_and_global_ranking(server, monkeypatch):
    _, index = server
    revisions = tuple(str(i) for i in range(2 * qdrant._REVISION_BATCH_SIZE + 1))
    middle = revisions[len(revisions) // 2]
    index.upsert(
        (
            _record("first", "0", 2.0),
            _record("low", middle, 1.0),
            _record("last", revisions[-1], 4.0),
            _record("second", revisions[-1], 3.0),
            _record("seen", middle, 8.0),
            _record("foreign", "0", 7.0, workspace_id="other"),
            _record("other-kb", "0", 6.0, knowledge_base_id="other"),
            _record("outside", "old", 5.0),
        )
    )
    scope = VectorScope("ws", "kb", revisions, ("seen",))
    for search, query in (
        (index.dense_search, (1.0, 0.0)),
        (index.sparse_search, SparseEncoding((1,), (1.0,))),
    ):
        hits = search(query, scope=scope, limit=3)
        assert [hit.payload["chunk_id"] for hit in hits] == ["last", "second", "first"]
        with monkeypatch.context() as patch:
            patch.setattr(qdrant, "_REVISION_BATCH_SIZE", len(revisions))
            baseline = search(query, scope=scope, limit=3)
        assert [hit.point_id for hit in hits] == [hit.point_id for hit in baseline]
        assert [hit.score for hit in hits] == pytest.approx([hit.score for hit in baseline])


@pytest.mark.parametrize("_round", range(5))
def test_concurrent_initialization_validates_winning_collection(server, monkeypatch, _round):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    client, _ = server
    index = qdrant.QdrantVectorIndex(
        url="", client=client, collection_name=uuid4().hex, dense_vector_size=2
    )
    check = client.collection_exists
    barrier = Barrier(4)

    def simultaneous_check(name):
        exists = check(name)
        assert not exists
        barrier.wait(timeout=10)
        return exists

    monkeypatch.setattr(client, "collection_exists", simultaneous_check)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(index.ensure_collection) for _ in range(4)]
        for future in futures:
            future.result()
    assert set(client.get_collection(index.collection_name).payload_schema) == set(
        qdrant._KEYWORD_FIELDS
    )
