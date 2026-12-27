"""Opt-in local Docker only. Project real ORM column names/types without FK fixture setup."""

import os
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import Column, MetaData, Table, create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from packages.agent_runtime import models as _runtime  # noqa: F401
from packages.control_plane import models as _control  # noqa: F401
from packages.core.database import Base
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import models as _evaluation  # noqa: F401
from packages.evaluation.evidence import models as _evidence  # noqa: F401
from packages.evaluation.history import models as _history  # noqa: F401
from packages.evaluation.online import models as _online  # noqa: F401
from packages.knowledge import models as _knowledge  # noqa: F401
from packages.knowledge.contracts import RetrievalQuery
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.retrieval import HybridKnowledgeRetriever
from packages.knowledge.snapshots import _content_hash
from packages.knowledge.vector_gc import VectorIdentity, VectorPage, collect_page
from packages.knowledge.vector_gc_postgres import _FENCED
from packages.wiki import models as _wiki  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.getenv("AGENTHUB_RAG05_DOCKER") != "1", reason="requires opt-in disposable PostgreSQL"
)


def docker(*args):
    host = (
        "npipe:////./pipe/dockerDesktopLinuxEngine"
        if sys.platform == "win32"
        else "unix:///var/run/docker.sock"
    )
    return subprocess.check_output(
        ["docker", "--host", host, *args],
        text=True,
        timeout=45,
        env={k: v for k, v in os.environ.items() if not k.startswith("DOCKER_")},
    ).strip()


@pytest.fixture(scope="module")
def database():
    schema = MetaData()
    for name in _FENCED:
        Table(name, schema, *(Column(c.name, c.type) for c in Base.metadata.tables[name].columns))
    password = uuid4().hex
    container = docker(
        "run",
        "--rm",
        "--detach",
        "--pull=never",
        "--publish",
        "127.0.0.1::5432",
        "--env",
        f"POSTGRES_PASSWORD={password}",
        "postgres:16-alpine",
    )
    try:
        host, port = docker("port", container, "5432/tcp").rsplit(":", 1)
        assert host == "127.0.0.1"
        url = f"postgres:{password}@127.0.0.1:{int(port)}/postgres"
        engine = create_engine("postgresql+psycopg://" + url)
        try:
            deadline = time.monotonic() + 30
            while "accepting connections" not in docker(
                "exec", container, "sh", "-c", "pg_isready -h 127.0.0.1 -U postgres || true"
            ):
                if time.monotonic() > deadline:
                    pytest.fail("Disposable PostgreSQL not ready")
                time.sleep(0.3)
            schema.create_all(engine)
            yield "postgresql+asyncpg://" + url, schema
        finally:
            engine.dispose()
    finally:
        docker("stop", "--time", "1", container)


@pytest.mark.asyncio
async def test_references_recheck_and_races(database):
    engine = create_async_engine(database[0])
    factory = async_sessionmaker(engine)
    ws, kb, doc = uuid4(), uuid4(), uuid4()

    def point():
        chunk = uuid4().hex * 2
        return VectorIdentity(
            str(ws), str(kb), str(doc), str(uuid4()), chunk, deterministic_point_id(chunk)
        )

    orphan, retired, active, version, evaluation, snapshot, job, foreign = [
        point() for _ in range(8)
    ]
    foreign = replace(foreign, knowledge_base_id=str(uuid4()), document_id=str(uuid4()))
    deleted = replace(point(), knowledge_base_id=str(uuid4()), document_id=str(uuid4()))
    compact = point()
    points = (
        orphan,
        retired,
        active,
        version,
        evaluation,
        snapshot,
        job,
        foreign,
        deleted,
        compact,
    )
    index = Mock(collection_name="test")
    index.gc_page.return_value = VectorPage(len(points), points, None)

    async def run(approval=None):
        return await collect_page(factory, index, ws, approval=approval)

    try:
        async with factory.begin() as session:

            async def insert(table, **values):
                await session.execute(database[1].tables[table].insert().inline().values(**values))

            await insert("workspaces", id=ws, name="test", organization_id=uuid4())
            await insert("knowledge_bases", id=kb, workspace_id=ws)
            await insert("knowledge_bases", id=foreign.knowledge_base_id, workspace_id=uuid4())
            await insert("documents", id=doc, workspace_id=ws, knowledge_base_id=kb)
            for i, p in enumerate((retired, active)):
                ids = dict(workspace_id=ws, knowledge_base_id=kb, document_id=doc)
                await insert(
                    "document_revisions",
                    **ids,
                    id=p.document_revision_id,
                    ingestion_status="READY",
                    revision_number=i + 1,
                    lifecycle_status="ACTIVE" if i else "RETIRED",
                )
                await insert(
                    "document_chunks",
                    **ids,
                    document_revision_id=p.document_revision_id,
                    chunk_id=p.chunk_id,
                )
            await insert(
                "agent_versions",
                workspace_id=ws,
                resolved_spec={"legacy": [{"revision": version.document_revision_id.upper()}]},
            )
            await insert(
                "evaluation_dataset_items",
                workspace_id=ws,
                expected={
                    "relevant_chunk_ids": [evaluation.chunk_id],
                    "point_id": compact.point_id.replace("-", ""),
                },
            )
            await insert(
                "knowledge_snapshot_items",
                workspace_id=ws,
                document_revision_id=snapshot.document_revision_id,
            )
            await insert(
                "ingestion_jobs",
                workspace_id=ws,
                document_revision_id=job.document_revision_id,
                status="PROCESSING",
            )
        preview = await run()
        assert preview.candidates == 3 and preview.digest
        assert (await run("0" * 64)).status == "stale"
        async with factory.begin() as writer:
            await writer.execute(text("LOCK TABLE ingestion_jobs IN ROW EXCLUSIVE MODE"))
            # A matching preview must neither conflict with ordinary writers
            # nor dispatch a deletion, even while a new reference is uncommitted.
            await writer.execute(
                text(
                    "INSERT INTO evaluation_experiment_variants "
                    "(workspace_id,effective_knowledge_snapshots) "
                    "VALUES (:w, jsonb_build_array(CAST(:r AS text)))"
                ),
                {"w": ws, "r": retired.document_revision_id},
            )
            blocked = await run(preview.digest)
            assert blocked.status == "apply_disabled" and blocked.submitted == 0
        assert (await run(preview.digest)).status == "stale"
        index.delete_gc_points.assert_not_called()
        fresh = await run()
        assert fresh.candidates == 2
        assert (await run(fresh.digest)).submitted == 0
        index.delete_gc_points.assert_not_called()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pinned_title_filter_validates_unfiltered_membership(database):
    engine = create_async_engine(database[0])
    factory = async_sessionmaker(engine)
    ws, kb, sid = uuid4(), uuid4(), uuid4()
    pairs = sorted([(uuid4(), uuid4()), (uuid4(), uuid4())])
    scope = dict(workspace_id=ws, knowledge_base_id=kb)
    digest = _content_hash(kb, pairs)
    query = RetrievalQuery("test", str(kb), str(sid), expected_snapshot_hash=digest)
    context = SimpleNamespace(workspace_id=str(ws))
    try:
        async with factory.begin() as session:
            tables = database[1].tables
            await session.execute(
                tables["knowledge_snapshots"]
                .insert()
                .values(**scope, id=sid, content_hash=digest, snapshot_schema_version=1)
            )
            for (doc, rev), name in zip(reversed(pairs), ("A1B", "A_B"), strict=True):
                await session.execute(
                    tables["documents"].insert().values(**scope, id=doc, name=name)
                )
                await session.execute(
                    tables["knowledge_snapshot_items"]
                    .insert()
                    .values(**scope, snapshot_id=sid, document_id=doc, document_revision_id=rev)
                )
            reader = HybridKnowledgeRetriever(
                session=session,
                dense_embedder=None,
                sparse_encoder=None,
                reranker=None,
                vector_index=None,
            )
            # Frozen membership alone does not grant read access to a missing revision.
            assert (await reader._snapshot_scope(session, context, query))[2] == ()
            for (doc, rev), lifecycle in zip(pairs, ("RETIRED", "ACTIVE"), strict=True):
                await session.execute(
                    tables["document_revisions"]
                    .insert()
                    .values(
                        **scope,
                        id=rev,
                        document_id=doc,
                        ingestion_status="READY",
                        lifecycle_status=lifecycle,
                    )
                )
            assert len((await reader._snapshot_scope(session, context, query))[2]) == 2
            filtered = replace(query, document_title="a_b")
            assert (await reader._snapshot_scope(session, context, filtered))[2] == (
                str(pairs[0][1]),
            )
            await session.execute(
                tables["wiki_source_revocations"]
                .insert()
                .values(**scope, document_revision_id=pairs[0][1])
            )
            assert (await reader._snapshot_scope(session, context, filtered))[2] == ()
            assert (await reader._snapshot_scope(session, context, query))[2] == (str(pairs[1][1]),)
            # Even if no title is now readable, still check the entire unfiltered pin.
            items = tables["knowledge_snapshot_items"]
            await session.execute(
                items.update()
                .where(items.c.document_id == pairs[1][0])
                .values(document_revision_id=uuid4())
            )
            with pytest.raises(AgentHubError, match="snapshot"):
                await reader._snapshot_scope(session, context, filtered)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_gc_cannot_treat_rls_hidden_parents_as_orphans(database):
    engine = create_async_engine(database[0])
    ws, kb = uuid4(), uuid4()
    chunk = uuid4().hex * 2
    point = VectorIdentity(
        str(ws), str(kb), str(uuid4()), str(uuid4()), chunk, deterministic_point_id(chunk)
    )
    index = Mock(collection_name="test")
    index.gc_page.return_value = VectorPage(1, (point,), None)
    try:
        async with engine.connect() as conn, conn.begin():
            await conn.execute(text("INSERT INTO workspaces(id) VALUES (:id)"), {"id": ws})
            await conn.execute(
                text("INSERT INTO knowledge_bases(id, workspace_id) VALUES (:id, :ws)"),
                {"id": kb, "ws": uuid4()},
            )
            for sql in (
                "CREATE ROLE scoped_gc",
                "GRANT SELECT ON ALL TABLES IN SCHEMA public TO scoped_gc",
                "ALTER TABLE knowledge_bases ENABLE ROW LEVEL SECURITY",
                "SET LOCAL ROLE scoped_gc",
            ):
                await conn.execute(text(sql))
            scoped = async_sessionmaker(conn)
            report = await collect_page(scoped, index, ws)
            assert report.candidates == 0 and report.status == "incomplete_visibility"
            index.delete_gc_points.assert_not_called()
            await conn.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_gc_retains_reference_hidden_only_in_history(database):
    engine = create_async_engine(database[0])
    ws = uuid4()
    chunk = uuid4().hex * 2
    point = VectorIdentity(
        str(ws), str(uuid4()), str(uuid4()), str(uuid4()), chunk, deterministic_point_id(chunk)
    )
    index = Mock(collection_name="test")
    index.gc_page.return_value = VectorPage(1, (point,), None)
    try:
        async with engine.connect() as conn, conn.begin():
            await conn.execute(text("INSERT INTO workspaces(id) VALUES (:id)"), {"id": ws})
            await conn.execute(
                database[1]
                .tables["agent_versions"]
                .insert()
                .values(workspace_id=ws, resolved_spec={"chunk": chunk})
            )
            for sql in (
                "CREATE ROLE scoped_history",
                "GRANT SELECT ON ALL TABLES IN SCHEMA public TO scoped_history",
                "ALTER TABLE agent_versions ENABLE ROW LEVEL SECURITY",
                "SET LOCAL ROLE scoped_history",
            ):
                await conn.execute(text(sql))
            report = await collect_page(async_sessionmaker(conn), index, ws)
            assert report.candidates == 0 and report.status == "incomplete_visibility"
            await conn.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_hydration_rejects_mismatched_revision_owner(database):
    engine = create_async_engine(database[0])
    ws, kb, sid, doc, rev = (uuid4() for _ in range(5))
    scope = dict(workspace_id=ws, knowledge_base_id=kb)
    member = dict(**scope, document_id=doc, document_revision_id=rev)
    tables = database[1].tables
    try:
        async with async_sessionmaker(engine).begin() as session:
            await session.execute(tables["documents"].insert().values(**scope, id=doc))
            await session.execute(
                tables["document_revisions"].insert().values(**scope, id=rev, document_id=uuid4())
            )
            await session.execute(
                tables["knowledge_snapshot_items"].insert().values(**member, snapshot_id=sid)
            )
            await session.execute(
                tables["document_chunks"]
                .insert()
                .values(**member, id=uuid4(), chunk_id="bad-owner")
            )
            reader = HybridKnowledgeRetriever(
                session=session,
                dense_embedder=None,
                sparse_encoder=None,
                reranker=None,
                vector_index=None,
            )
            assert not await reader._load_chunks(
                session,
                **scope,
                snapshot_id=sid,
                revision_ids=(str(rev),),
                chunk_ids={"bad-owner"},
            )
    finally:
        await engine.dispose()
