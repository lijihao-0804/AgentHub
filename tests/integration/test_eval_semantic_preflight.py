"""Semantic preflight on disposable loopback PostgreSQL with session-local tables."""

import hashlib
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import contamination as preflight
from packages.evaluation.models import EvaluationExperimentVariant
from packages.knowledge.snapshots import _content_hash

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_semantic_preflight(monkeypatch):
    url = os.getenv("AGENTHUB_CONTAMINATION_DISPOSABLE_URL")
    if not url:
        pytest.skip("Requires a disposable local PostgreSQL database")
    parsed = make_url(url)
    assert parsed.host == "127.0.0.1" and not parsed.query
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            await _exercise(session, monkeypatch)
    finally:
        await engine.dispose()


async def test_local_multilingual_encoder(monkeypatch):
    """Tiny end-to-end probe using the configured, cached multilingual MiniLM."""
    url = os.getenv("AGENTHUB_CONTAMINATION_DISPOSABLE_URL")
    local = os.getenv("RAG_LOCAL_MINILM")
    if not url or not local:
        pytest.skip("Requires a cached MiniLM and disposable local PostgreSQL")
    parsed = make_url(url)
    assert parsed.host == "127.0.0.1" and not parsed.query
    from packages.core.config.settings import get_settings
    from packages.evaluation.semantic_match import current_encoder_hash

    for name, value in {
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "AGENTHUB_KNOWLEDGE_EMBEDDING_PROVIDER": "local",
        "AGENTHUB_KNOWLEDGE_EMBEDDING_MODEL": local,
        "AGENTHUB_KNOWLEDGE_EMBEDDING_DEVICE": "cpu",
        "AGENTHUB_KNOWLEDGE_DENSE_VECTOR_SIZE": "384",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    engine = create_async_engine(url)
    try:
        fingerprint = current_encoder_hash()
        async with AsyncSession(engine) as session:
            await _exercise(session, monkeypatch, fingerprint)
    finally:
        get_settings.cache_clear()
        await engine.dispose()


async def _exercise(session, monkeypatch, fingerprint=None):
    matcher = Mock(return_value=False)
    if fingerprint is None:
        monkeypatch.setitem(
            sys.modules, "packages.evaluation.semantic_match", SimpleNamespace(matches=matcher)
        )
    ws, other, version, kb, doc, first, second = (uuid4() for _ in range(7))
    policy = {"encoder_hash": "b" * 64, "threshold": 0.85}
    params = dict(
        ws=ws,
        other=other,
        v=version,
        kb=kb,
        doc=doc,
        first=first,
        second=second,
        source=json.dumps({"semantic_exclusion": policy}),
    )

    async def sql(statement, **kw):
        await session.execute(text(statement), {**params, **kw})

    for table in (
        "evaluation_dataset_items(workspace_id uuid, dataset_version_id uuid, split text,"
        " source_provenance jsonb, expected jsonb)",
        "document_revisions(workspace_id uuid, knowledge_base_id uuid, document_id uuid, id uuid)",
        "document_chunks(workspace_id uuid, knowledge_base_id uuid, document_id uuid,"
        " document_revision_id uuid, ordinal int, normalized_content_hash text, text text)",
        "knowledge_snapshots(workspace_id uuid, knowledge_base_id uuid, id uuid,"
        " content_hash text, snapshot_schema_version int)",
        "knowledge_snapshot_items(workspace_id uuid, knowledge_base_id uuid, snapshot_id uuid,"
        " document_id uuid, document_revision_id uuid)",
    ):
        await sql("CREATE TEMP TABLE " + table)

    await sql("""INSERT INTO pg_temp.evaluation_dataset_items VALUES
        (:ws,:v,'DEV','{}','{}'), (:other,:v,'DEV',:source,'{}'),
        (:ws,:other,'DEV',:source,'{}'), (:ws,:v,'HOLDOUT',:source,'{}'),
        (:ws,:v,'DEV',:source,'{"answer": "private"}')""")

    async def freeze(rev):
        snapshot = uuid4()
        digest = _content_hash(kb, [(doc, rev)])
        await sql("INSERT INTO pg_temp.document_revisions VALUES (:ws,:kb,:doc,:rev)", rev=rev)
        await sql(
            "INSERT INTO pg_temp.knowledge_snapshots VALUES (:ws,:kb,:id,:digest,1)",
            id=snapshot,
            digest=digest,
        )
        await sql(
            "INSERT INTO pg_temp.knowledge_snapshot_items VALUES (:ws,:kb,:id,:doc,:rev)",
            id=snapshot,
            rev=rev,
        )
        return EvaluationExperimentVariant(
            workspace_id=ws,
            effective_knowledge_snapshots=[
                {
                    "binding_mode": "LATEST",
                    "knowledge_base_id": str(kb),
                    "snapshot_id": str(snapshot),
                    "snapshot_content_hash": digest,
                }
            ],
        )

    baseline, candidate = await freeze(first), await freeze(second)

    async def chunk(rev, ordinal, value, workspace=ws):
        await sql(
            "INSERT INTO pg_temp.document_chunks VALUES (:ws,:kb,:doc,:rev,:n,:hash,:value)",
            ws=workspace,
            rev=rev,
            n=ordinal,
            hash=hashlib.sha256(value.encode()).hexdigest(),
            value=value,
        )

    async def check(*variants):
        matcher.reset_mock()
        await preflight.assert_clean_knowledge(
            session,
            workspace_id=ws,
            dataset_version_id=version,
            split="DEV",
            variants=list(variants),
        )

    async def blocked(code="EVALUATION_KNOWLEDGE_UNVERIFIABLE"):
        with pytest.raises(AgentHubError) as caught:
            await check(baseline, candidate)
        assert (caught.value.code, caught.value.status_code) == (code, 409)
        assert "private" not in caught.value.message
        if code.endswith("UNVERIFIABLE"):
            matcher.assert_not_called()

    if fingerprint:
        config = {"semantic_exclusion": {"encoder_hash": fingerprint, "threshold": 0.80}}
        await sql(
            """UPDATE pg_temp.evaluation_dataset_items
            SET source_provenance=:policy, expected=:label
            WHERE workspace_id=:ws AND dataset_version_id=:v AND split='DEV'
                AND expected ? 'answer'""",
            policy=json.dumps(config),
            label=json.dumps({"answer": "The museum is closed every Monday."}),
        )
        await chunk(first, 0, "博物馆旁的地铁车站有三个出口。")
        await chunk(second, 0, "每逢星期一，")
        await chunk(second, 1, "博物馆不开放。")
        await check(baseline)
        await blocked("EVALUATION_KNOWLEDGE_SEMANTIC_MATCH")
        return

    await chunk(first, 1, "tail")
    await chunk(first, 0, "head")
    await chunk(second, 0, "foreign", other)
    await chunk(other, 0, "unfrozen")
    await check(baseline)
    matcher.assert_called_once_with(["private"], [["head", "tail"]], **policy)
    await blocked()
    await chunk(second, 0, "second")
    await check(baseline, candidate, baseline)
    assert sorted(matcher.call_args.args[1]) == [["head", "tail"], ["second"]]
    matcher.return_value = True
    await blocked("EVALUATION_KNOWLEDGE_SEMANTIC_MATCH")
    matcher.return_value = False

    for limit in ("_MAX_CHUNKS", "_MAX_MEMBERS", "_MAX_TOTAL_CHARS", "_MAX_ANSWERS"):
        with monkeypatch.context() as patch:
            patch.setattr(preflight, limit, 0)
            await blocked()

    for ordinal in (0, 2):
        await sql("UPDATE pg_temp.document_chunks SET ordinal=:n WHERE text='tail'", n=ordinal)
        await blocked()
    await sql("UPDATE pg_temp.document_chunks SET ordinal=1 WHERE text='tail'")
    await sql("UPDATE pg_temp.document_chunks SET text='modified' WHERE text='tail'")
    await blocked()
    await sql("UPDATE pg_temp.document_chunks SET text='tail' WHERE text='modified'")
    await sql(
        """INSERT INTO pg_temp.evaluation_dataset_items VALUES
        (:ws,:v,'DEV',:source,'{"answer": "another"}')""",
        source=json.dumps({"semantic_exclusion": {**policy, "threshold": 0.9}}),
    )
    await blocked()
    await sql("""UPDATE pg_temp.evaluation_dataset_items SET source_provenance=:source,
        expected='{"answer": 42}' WHERE expected->>'answer'='another'""")
    await blocked()
