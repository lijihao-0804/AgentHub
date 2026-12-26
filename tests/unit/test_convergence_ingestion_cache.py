"""Production splitters and cache SQL with synthetic in-memory rows only."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.knowledge.chunking_policy import ChunkingPolicy, ChunkingStrategy
from packages.knowledge.contracts import SparseEncoding
from packages.knowledge.parser_types import ParsedBlock, ParsedDocument
from packages.knowledge.vector_cache import encoder_fingerprint, resolve_document_vectors


@pytest.fixture
def cache():
    engine = create_engine("sqlite://")
    with Session(engine) as db:
        db.connection().exec_driver_sql(
            "CREATE TABLE document_vector_cache (workspace_id TEXT, modality TEXT, "
            "encoder_fingerprint TEXT, text_hash TEXT, vector BLOB, vector_sha256 BLOB, "
            "PRIMARY KEY(workspace_id, modality, encoder_fingerprint, text_hash))"
        )
        db.commit()

        @asynccontextmanager
        async def transaction():
            with db.begin():
                yield

        @asynccontextmanager
        async def factory():
            async def execute(stmt):
                return db.execute(stmt)

            yield SimpleNamespace(execute=execute, begin=transaction)

        yield factory, db
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(ChunkingStrategy))
@pytest.mark.parametrize("modality", ["dense", "sparse"])
async def test_revision_reordering_counts_real_encoder_inputs(cache, strategy, modality):
    factory, db = cache
    policy = ChunkingPolicy(strategy, 80, 0)
    workspace = uuid4()
    calls = []

    def encode(batch):
        assert not db.in_transaction()
        calls.append(list(batch))
        return [
            (float(ord(t[0])),) if modality == "dense" else SparseEncoding((ord(t[0]),), (1.0,))
            for t in batch
        ]

    async def revision(texts, owner=workspace, key="a"):
        parsed = ParsedDocument(tuple(ParsedBlock(t, {"type": "text_range"}) for t in texts))
        chunks = policy.build(uuid4(), parsed, media_type="text/plain")
        assert [c.text for c in chunks] == texts
        vectors = await resolve_document_vectors(
            factory,
            owner,
            [c.text for c in chunks],
            encode,
            modality=modality,
            fingerprint=key * 64,
            dimension=1 if modality == "dense" else None,
        )
        return {c.chunk_id for c in chunks}, vectors

    first, before = await revision(["alpha", "beta", "alpha"])
    second, after = await revision(["beta", "alpha", "alpha"])
    assert not first & second and after == (before[1], before[0], before[0])
    assert calls == [["alpha", "beta"]]
    await revision(["beta", "gamma", "alpha"])
    await revision(["beta", "gamma", "alpha"], owner=uuid4())
    await revision(["beta", "gamma", "alpha"], key="b")
    assert calls[1:] == [["gamma"], ["beta", "gamma", "alpha"], ["beta", "gamma", "alpha"]]


@pytest.mark.asyncio
async def test_wrong_row_with_valid_payload_digest_is_repaired(cache):
    factory, db = cache
    workspace = uuid4()
    calls = []

    def encode(batch):
        calls.append(batch)
        return [(float(len(t)),) for t in batch]

    async def resolve():
        return await resolve_document_vectors(
            factory,
            workspace,
            ["a", "long"],
            encode,
            modality="dense",
            dimension=1,
            fingerprint="c" * 64,
        )

    assert await resolve() == ((1.0,), (4.0,))
    with db.begin():
        db.connection().exec_driver_sql(
            "UPDATE document_vector_cache SET (vector, vector_sha256) = "
            "(SELECT vector, vector_sha256 FROM document_vector_cache WHERE rowid=1) WHERE rowid=2"
        )
    assert await resolve() == ((1.0,), (4.0,))
    assert len(calls) == 2 and len(calls[1]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fingerprint", [None, "invalid", "a" * 64])
async def test_lost_attempt_does_not_publish_cached_values(cache, fingerprint):
    factory, db = cache
    owner = AsyncMock(side_effect=[None, RuntimeError("lost")])
    with pytest.raises(RuntimeError, match="lost"):
        await resolve_document_vectors(
            factory,
            uuid4(),
            ["alpha"],
            lambda batch: [(1.0,)],
            modality="dense",
            dimension=1,
            fingerprint=fingerprint,
            check_owner=owner,
        )
    assert not db.connection().exec_driver_sql("SELECT 1 FROM document_vector_cache").all()


def test_different_deployments_with_same_model_alias_do_not_share_identity():
    def identity(host):
        adapter = SimpleNamespace(base_url=host, document_cache_fingerprint=lambda: "d" * 64)
        return encoder_fingerprint(adapter)

    assert identity("https://a.invalid") != identity("https://b.invalid")
