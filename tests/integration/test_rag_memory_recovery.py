"""Synthetic recovery checks. Opt in with AGENTHUB_RAG_RECOVERY_DOCKER=1."""

import asyncio
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from qdrant_client import models
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from apps.worker.tasks.memory_governance import govern_page
from packages.knowledge.adapters.fakes import (
    DeterministicFakeDenseEmbedder,
    DeterministicFakeSparseEncoder,
)
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.contracts import KnowledgeProviderError
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_gc import collect_page
from packages.memory.models import WorkspaceMemory
from packages.memory.store import content_hash
from tests.integration import test_rag01_qdrant as vector
from tests.integration import test_rag05_gc_postgres as pg
from tests.integration.test_rag01_qdrant import server  # noqa: F401
from tests.integration.test_rag05_gc_postgres import database  # noqa: F401
from tests.integration.test_rag_docker_stress import seed


def test_acknowledged_write_is_not_ready(monkeypatch):
    client = vector.QdrantClient(":memory:")
    index = QdrantVectorIndex(url="", client=client, collection_name="docs", dense_vector_size=2)
    try:
        monkeypatch.setattr(
            client,
            "upsert",
            lambda *a, **kw: models.UpdateResult(
                operation_id=1, status=models.UpdateStatus.ACKNOWLEDGED
            ),
        )
        with pytest.raises(KnowledgeProviderError) as exc:
            index.upsert([vector._record("chunk", "rev", 1.0)])
        assert exc.value.code == "QDRANT_UNAVAILABLE"
    finally:
        index.close()


@pytest.fixture(scope="module")
def isolated():
    if os.getenv("AGENTHUB_RAG_RECOVERY_DOCKER") != "1":
        pytest.skip("requires disposable Docker services")
    docker = pg.docker
    name = "rag-recovery-" + uuid4().hex
    docker("network", "create", name)
    containers = {}

    def run(command, *args):
        if command == "run":
            cid = docker(command, "--network", name, "--cpus=1", *args)
            containers[args[-1]] = cid
            return cid
        return docker(command, *args)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pg, "docker", run)
            patch.setattr(vector, "_docker", run)
            yield containers
    finally:
        docker("network", "rm", name)


@pytest.fixture(scope="module")
def broker(isolated):
    cid = pg.docker(
        "run", "--rm", "--detach", "--pull=never", "--publish", "127.0.0.1::6379", "redis:7-alpine"
    )
    try:
        host, port = pg.docker("port", cid, "6379/tcp").rsplit(":", 1)
        assert host == "127.0.0.1"
        for _ in range(30):
            if pg.docker("exec", cid, "redis-cli", "ping") == "PONG":
                break
            time.sleep(0.2)
        yield int(port)
    finally:
        pg.docker("rm", "--force", cid)


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated")
async def test_batch_lock_then_replay(database, server):  # noqa: F811
    engine = create_async_engine(database[0], connect_args={"command_timeout": 5})
    factory = async_sessionmaker(engine)
    index = QdrantVectorIndex(
        url="", client=server[0], collection_name=uuid4().hex, dense_vector_size=16
    )
    index.ensure_collection()
    args = (
        database[1].tables,
        index,
        DeterministicFakeDenseEmbedder(16),
        DeterministicFakeSparseEncoder(),
    )
    try:
        async with factory.begin() as writer:
            await writer.execute(text("LOCK TABLE document_chunks IN ACCESS EXCLUSIVE MODE"))
            async with engine.connect() as conn:
                await conn.execute(text("SET statement_timeout = '500ms'"))
                await conn.commit()
                start = time.monotonic()
                with pytest.raises(DBAPIError) as err:
                    await seed(async_sessionmaker(conn), *args)
                assert err.value.orig.sqlstate == "57014"
                print(f"blocked batch={time.monotonic() - start:.3f}s")
                assert await conn.scalar(text("SELECT count(*) FROM documents")) == 0
                await conn.execute(text("RESET statement_timeout"))
                await conn.commit()
        assert server[0].count(index.collection_name, exact=True).count == 0
        start = time.monotonic()
        await seed(factory, *args)
        assert server[0].count(index.collection_name, exact=True).count == 1025
        print(f"fresh batch={time.monotonic() - start:.3f}s")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated")
async def test_gc_timeout_and_lost_response(database, server, monkeypatch):  # noqa: F811
    engine = create_async_engine(database[0], connect_args={"command_timeout": 8})
    factory = async_sessionmaker(engine)
    client, index = server
    ws = uuid4()
    chunk = uuid4().hex * 2
    record = replace(
        vector._record(
            chunk,
            str(uuid4()),
            1.0,
            workspace_id=str(ws),
            knowledge_base_id=str(uuid4()),
            document_id=str(uuid4()),
        ),
        point_id=deterministic_point_id(chunk),
    )
    try:
        async with factory.begin() as session:
            await session.execute(text("INSERT INTO workspaces(id) VALUES (:id)"), {"id": ws})
        # Simulate a downgraded reply after the server persisted the point.
        upsert = client.upsert

        def acknowledged(*args, **kwargs):
            result = upsert(*args, **kwargs)
            return models.UpdateResult(
                operation_id=result.operation_id, status=models.UpdateStatus.ACKNOWLEDGED
            )

        with monkeypatch.context() as patch:
            patch.setattr(client, "upsert", acknowledged)
            with pytest.raises(KnowledgeProviderError) as write:
                index.upsert([record])
            assert write.value.code == "QDRANT_UNAVAILABLE"
        index.upsert([record])
        preview = await collect_page(factory, index, ws)
        assert preview.candidates == 1
        async with factory.begin() as writer:
            await writer.execute(text("LOCK TABLE agent_versions IN ACCESS EXCLUSIVE MODE"))
            start = time.monotonic()
            async with asyncio.timeout(4):
                busy = await collect_page(factory, index, ws, approval=preview.digest)
            assert busy.status == "busy" and busy.submitted == 0
            print(f"GC busy={time.monotonic() - start:.3f}s")
        original = client.delete
        calls = 0

        def lose_response(**kwargs):
            nonlocal calls
            calls += 1
            original(**kwargs)
            raise TimeoutError

        monkeypatch.setattr(client, "delete", lose_response)
        blocked = await collect_page(factory, index, ws, approval=preview.digest)
        assert blocked.status == "apply_disabled" and blocked.submitted == calls == 0
        # Lost response is still an adapter contract on disposable points.
        with pytest.raises(KnowledgeProviderError) as err:
            index.delete_gc_points(ws, index.gc_page(ws).points)
        assert err.value.code == "UNKNOWN_OUTCOME"
        async with factory.begin() as writer:
            await writer.execute(text("LOCK TABLE agent_versions IN ROW EXCLUSIVE MODE NOWAIT"))
        assert (await collect_page(factory, index, ws, approval=preview.digest)).status == "stale"
        assert calls == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_idle_archive_cursor_recovery(isolated, database, broker):  # noqa: F811
    engine = create_async_engine(database[0], connect_args={"command_timeout": 8})
    factory = async_sessionmaker(engine)
    ws, agent = uuid4(), uuid4()
    try:
        async with factory.begin() as session:
            await session.execute(
                CreateTable(WorkspaceMemory.__table__, include_foreign_key_constraints=[])
            )
            for owner in (None, uuid4()):
                session.add(
                    WorkspaceMemory(
                        workspace_id=ws,
                        agent_id=agent,
                        owner_user_id=owner,
                        content="synthetic",
                        content_hash=content_hash("synthetic"),
                        created_at=datetime.now(UTC) - timedelta(days=200),
                    )
                )
        async with Redis(
            host="127.0.0.1", port=broker, decode_responses=True, socket_timeout=3
        ) as redis:

            async def page():
                return await govern_page(factory, redis, ws, limit=1)

            async with factory.begin() as writer:
                await writer.execute(
                    select(WorkspaceMemory)
                    .where(WorkspaceMemory.owner_user_id.is_(None))
                    .with_for_update()
                )
                assert await page() == 0
                assert await page() == 1
            assert await page() == 1
            assert await page() == 0
        await engine.dispose()
        cid = isolated["postgres:16-alpine"]
        pg.docker("restart", cid)
        deadline = time.monotonic() + 30
        while "accepting connections" not in pg.docker(
            "exec", cid, "sh", "-c", "pg_isready -h 127.0.0.1 -U postgres || true"
        ):
            if time.monotonic() > deadline:
                pytest.fail("PostgreSQL restart timed out")
            await asyncio.sleep(0.25)
        host, port = pg.docker("port", cid, "5432/tcp").rsplit(":", 1)
        assert host == "127.0.0.1"
        engine = create_async_engine(
            make_url(database[0]).set(port=int(port)), connect_args={"command_timeout": 8}
        )
        factory = async_sessionmaker(engine)
        async with factory() as session:
            rows = (await session.scalars(select(WorkspaceMemory))).all()
            assert len(rows) == 2
            assert all(
                r.status == "SUPERSEDED" and r.provenance["archived_reason"] == "stale_low_value"
                for r in rows
            )
    finally:
        await engine.dispose()
