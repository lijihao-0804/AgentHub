"""Offline MEM-04 probe. Requires a cached MiniLM snapshot and local Docker."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.memory.models import WorkspaceMemory
from packages.memory.store import SqlAlchemyMemoryStore, content_hash
from scripts.benchmark_run_metrics import disposable_database

PAIRS = (
    ("航班座位希望靠窗", "I prefer a window seat on flights"),
    ("发票请寄到电子邮箱", "Send invoices by email"),
    ("不能吃花生", "Avoid peanuts in my food"),
    ("报告使用协调世界时", "Use UTC in reports"),
    ("出差时住无烟客房", "Book a non-smoking hotel room"),
    ("每周五备份数据库", "Back up the database every Friday"),
    ("Prefer trains over planes", "出行优先坐火车"),
    ("Meetings start after lunch", "午饭之后再开会"),
    ("Use dark mode for the editor", "编辑器用深色主题"),
    ("My preferred language is Spanish", "首选西班牙语"),
    ("Deliver packages to the front desk", "包裹放在前台"),
    ("Keep the temperature at 22 degrees", "温度设为二十二度"),
)


@pytest.mark.asyncio
async def test_local_minilm_pg_recall_and_fallback(monkeypatch):
    local = os.getenv("RAG_LOCAL_MINILM")
    if not local or os.getenv("MEM04_LOCAL_DOCKER") != "1":
        pytest.skip("requires explicit local MiniLM and Docker opt-in")
    assert Path(local).is_absolute() and Path(local, "model.safetensors").is_file()
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    dense = BgeM3DenseEmbedder(model_name=local, expected_dimension=384, device="cpu")
    assert len(dense.embed_query("synthetic")) == 384
    with disposable_database(concurrent=True) as url:
        engine = create_async_engine(url, connect_args={"command_timeout": 20})
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    CreateTable(WorkspaceMemory.__table__, include_foreign_key_constraints=[])
                )
            factory = async_sessionmaker(engine, expire_on_commit=False)
            keys = dict(workspace_id=uuid4(), agent_id=uuid4(), owner_user_id=uuid4())
            corpus = [target for target, _ in PAIRS] + [
                f"Archive shelf {i}" for i in range(257 - len(PAIRS))
            ]
            async with factory.begin() as session:
                insert = WorkspaceMemory.__table__.insert()
                base = datetime.now(UTC) - timedelta(hours=1)
                await session.execute(
                    insert,
                    [
                        dict(
                            **keys,
                            content=item,
                            content_hash=content_hash(item),
                            created_at=base + timedelta(seconds=i),
                        )
                        for i, item in enumerate(corpus)
                    ],
                )
                for extra in (dict(owner_user_id=uuid4()), dict(scope_tags=["other"])):
                    await session.execute(
                        insert,
                        dict(
                            **(keys | extra),
                            content="Excluded",
                            content_hash=content_hash("Excluded"),
                        ),
                    )
            lexical = SqlAlchemyMemoryStore(factory)
            hybrid = SqlAlchemyMemoryStore(factory, embedder=dense)
            for label, store in [("lexical", lexical), ("hybrid", hybrid)]:
                ranks = []
                for target, query in PAIRS:
                    hits = await store.select(**keys, query=query, limit=8)
                    ranks.append(next((i for i, h in enumerate(hits, 1) if h.content == target), 0))
                print(
                    label,
                    "ranks (0=miss)",
                    ranks,
                    "top1",
                    ranks.count(1),
                    "top8",
                    sum(map(bool, ranks)),
                )
                if label == "hybrid":
                    assert all(ranks)

            class FailSecond:
                seen = []
                embed_query = staticmethod(dense.embed_query)

                def embed_documents(self, texts):
                    self.seen.append(tuple(texts))
                    if len(self.seen) == 2:
                        raise RuntimeError("synthetic second batch failure")
                    return dense.embed_documents(texts)

            probe = FailSecond()
            degraded = SqlAlchemyMemoryStore(factory, embedder=probe)
            args = dict(**keys, query=PAIRS[0][1], limit=8)
            baseline = await lexical.select(**args)
            assert await hybrid.select(**args) != baseline
            assert await degraded.select(**args) == baseline
            assert list(map(len, probe.seen)) == [256, 1]
            assert set(probe.seen[0] + probe.seen[1]) == set(corpus)
            replay = await degraded.load(
                **keys,
                memory_ids=tuple(h.id for h in baseline),
                memory_content_hashes={str(h.id): h.content_hash for h in baseline},
            )
            assert replay == baseline and len(probe.seen) == 2
            print("fallback and replay top8 identical, excluded 2")
        finally:
            await engine.dispose()
