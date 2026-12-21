"""Opt-in offline checks against a local model and a disposable PostgreSQL instance."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.memory.contracts import MemorySnapshotIntegrityError
from packages.memory.models import WorkspaceMemory
from packages.memory.selection_policy import apply_memory_selection_policy
from packages.memory.store import SqlAlchemyMemoryStore, content_hash
from tests.unit.test_mem_p1a_governance import db  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_multilingual_local_ranking(db):  # noqa: F811
    path = os.getenv("AGENTHUB_AUDIT_BGE")
    if not path:
        pytest.skip("Set AGENTHUB_AUDIT_BGE to a local model directory")
    assert Path(path).is_absolute() and Path(path).is_dir()
    assert os.environ.get("HF_HUB_OFFLINE") == os.environ.get("TRANSFORMERS_OFFLINE") == "1"
    dense = BgeM3DenseEmbedder(model_name=path)
    assert len(dense.embed_query("vector check")) == 1024
    cases = [
        ("zh-en", "坐飞机喜欢靠窗的位置", "Prefer a window seat on flights"),
        ("en-zh", "avoid peanuts due to allergy", "对花生过敏，餐食中不可出现花生"),
        ("synonym", "automobile repairs", "My car needs servicing at a garage"),
        ("synonym", "physician appointments", "Schedule doctor visits before noon"),
        ("control", "orchid", "Water the orchid weekly"),
        ("control", "蓝莓", "早餐喜欢蓝莓酸奶"),
    ]
    targets = [db.add(content) for _, _, content in cases]
    for topic in ("camping", "gardening", "chess", "painting", "hiking", "swimming"):
        for i in range(17):
            db.add(f"Practice {topic} on day {i + 1}")
    db.add("Window frames need repairs")
    db.add("Book a seat near the aisle")
    db.add("Avoid driving during storms")
    db.add("喜欢靠窗的位置看书")
    tea = db.add("Prefer green tea")
    for embedder, policy, salience in [
        (None, "lexical_overlap_v1", 1000),
        (dense, "hybrid_v1", 1000),
        (dense, "hybrid_v1", 1),
    ]:
        tea.salience = salience
        store = SqlAlchemyMemoryStore(db.factory, embedder=embedder)
        for (label, query, _), target in zip(cases, targets, strict=True):
            hits = await store.select(**db.keys, query=query, limit=113)
            assert len(hits) == 113
            if embedder:
                assert any(hit.semantic_match for hit in hits)
            accepted = apply_memory_selection_policy(hits[:8], query=query, policy=policy)
            rank = next(i for i, hit in enumerate(hits, 1) if hit.id == target.id)
            found = any(hit.id == target.id for hit in accepted)
            matches = sum(hit.semantic_match for hit in hits)
            print(policy, salience, label, query, rank, found, matches, hits[0].content)
            if embedder:
                assert matches < len(hits)
                assert hits[0].id != tea.id
            if label == "control" or embedder:
                assert found


async def test_postgres_relevance_owner_expiry_and_stale_digest():
    if raw_url := os.getenv("AGENTHUB_TEST_DATABASE_URL"):
        url = make_url(raw_url)
    elif port := os.getenv("AUDIT_MEMORY_PG_PORT"):
        url = URL.create(
            "postgresql+asyncpg",
            username="postgres",
            password=os.environ["AUDIT_MEMORY_PG_PASSWORD"],
            host="127.0.0.1",
            port=int(port),
            database="postgres",
        )
    else:
        pytest.skip("Requires a disposable loopback PostgreSQL container")
    assert url.host in {"127.0.0.1", "::1", "localhost"} and url.drivername == "postgresql+asyncpg"
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            ddl = CreateTable(WorkspaceMemory.__table__, include_foreign_key_constraints=[])
            sql = str(ddl.compile(dialect=engine.dialect))
            await conn.exec_driver_sql(sql.replace("CREATE TABLE", "CREATE TEMP TABLE", 1))
            await conn.exec_driver_sql("SET search_path TO pg_temp")
            await conn.commit()
            factory = async_sessionmaker(conn, expire_on_commit=False)
            keys = dict(workspace_id=uuid4(), agent_id=uuid4(), owner_user_id=uuid4())
            now = datetime.now(UTC)

            def row(content, **kw):
                return WorkspaceMemory(
                    **(keys | kw), content=content, content_hash=content_hash(content)
                )

            target = row("Prefer window seats")
            expired = row("Former window seat", expires_at=now - timedelta(days=1), salience=900)
            popular = row("Prefer tea", salience=1000)
            async with factory.begin() as session:
                session.add_all(
                    [
                        target,
                        expired,
                        popular,
                        row("Other window", owner_user_id=uuid4()),
                        row("Shared window", owner_user_id=None),
                        row("Window elsewhere", workspace_id=uuid4()),
                        row("Window another agent", agent_id=uuid4()),
                        row("Conditional window", scope_tags=["home"]),
                    ]
                )
            store = SqlAlchemyMemoryStore(factory)
            hits = await store.select(**keys, query="window", limit=10)
            assert [hit.id for hit in hits] == [target.id, popular.id]
            frozen = dict(
                memory_ids=(target.id,), memory_content_hashes={target.id: hits[0].content_hash}
            )
            assert (await store.load(**keys, **frozen))[0].content == target.content
            async with factory.begin() as session:
                await session.execute(
                    update(WorkspaceMemory)
                    .where(WorkspaceMemory.id == target.id)
                    .values(content="Prefer aisle seats")
                )
            with pytest.raises(MemorySnapshotIntegrityError):
                await store.load(**keys, **frozen)
            assert await store.govern_active_memories(**keys, max_active=3, now=now) == 1
            async with factory() as session:
                assert (await session.get(WorkspaceMemory, expired.id)).status == "SUPERSEDED"
                assert (await session.get(WorkspaceMemory, target.id)).status == "ACTIVE"
    finally:
        await engine.dispose()
