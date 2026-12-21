"""Run on a disposable loopback PostgreSQL database using session-local tables."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.contamination import assert_clean_knowledge
from packages.evaluation.models import EvaluationExperimentVariant
from packages.knowledge.snapshots import _content_hash

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_frozen_split_preflight():
    url = os.getenv("AGENTHUB_CONTAMINATION_DISPOSABLE_URL")
    if not url:
        pytest.skip("Requires a disposable local PostgreSQL database")
    assert make_url(url).host == "127.0.0.1"
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            await _exercise(session)
    finally:
        await engine.dispose()


async def _exercise(session):
    ws, other, version, kb, doc, clean, copy, old, new = (uuid4() for _ in range(9))
    params = dict(ws=ws, other=other, v=version, kb=kb, doc=doc, clean=clean, copy=copy)
    for table in (
        "evaluation_dataset_items(workspace_id uuid, dataset_version_id uuid, split text,"
        " source_provenance jsonb)",
        "document_revisions(workspace_id uuid, id uuid)",
        "document_chunks(workspace_id uuid, document_revision_id uuid,"
        " normalized_content_hash text)",
        "knowledge_snapshots(workspace_id uuid, knowledge_base_id uuid, id uuid,"
        " content_hash text, snapshot_schema_version int)",
        "knowledge_snapshot_items(workspace_id uuid, knowledge_base_id uuid, snapshot_id uuid,"
        " document_id uuid, document_revision_id uuid)",
    ):
        await session.execute(text("CREATE TEMP TABLE " + table))

    async def sql(statement, **kw):
        await session.execute(text(statement), {**params, **kw})

    await sql(
        "INSERT INTO pg_temp.document_revisions VALUES (:ws,:copy),(:ws,:clean),(:other,:other)"
    )
    await sql(
        """INSERT INTO pg_temp.evaluation_dataset_items VALUES
        (:ws,:v,'DEV','{}'),
        (:other,:v,'DEV','{"excluded_document_revision_ids": null}'),
        (:ws,:other,'DEV','{"excluded_document_revision_ids": null}'),
        (:ws,:v,'HOLDOUT','{"excluded_document_revision_ids": null}')"""
    )

    async def freeze(snapshot, revision):
        digest = _content_hash(kb, [(doc, revision)])
        await sql(
            "INSERT INTO pg_temp.knowledge_snapshots VALUES (:ws,:kb,:id,:digest,1)",
            id=snapshot,
            digest=digest,
        )
        await sql(
            "INSERT INTO pg_temp.knowledge_snapshot_items VALUES (:ws,:kb,:id,:doc,:rev)",
            id=snapshot,
            rev=revision,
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

    baseline = await freeze(old, clean)
    candidate = await freeze(new, copy)
    statements = []
    connection = await session.connection()

    @event.listens_for(connection.sync_connection, "before_cursor_execute")
    def record(conn, cursor, statement, *args):
        statements.append(statement)

    async def check(*variants):
        statements.clear()
        await assert_clean_knowledge(
            session,
            workspace_id=ws,
            dataset_version_id=version,
            split="DEV",
            variants=list(variants),
        )

    async def blocked(*variants, code="EVALUATION_KNOWLEDGE_UNVERIFIABLE"):
        with pytest.raises(AgentHubError) as caught:
            await check(*variants)
        assert (caught.value.status_code, caught.value.code) == (409, code)
        assert all(str(uid) not in caught.value.message for uid in (ws, copy, old, new, other))

    await check(candidate)
    assert len(statements) == 1
    await sql("""INSERT INTO pg_temp.evaluation_dataset_items VALUES
        (:ws,:v,'DEV',jsonb_build_object('excluded_chunk_hashes',
                                        jsonb_build_array(repeat('a',64))))""")
    await sql("""INSERT INTO pg_temp.document_chunks VALUES
        (:ws,:copy,repeat('a',64)),(:other,:clean,repeat('a',64))""")
    await blocked(baseline)  # A foreign workspace cannot prove coverage.
    await blocked(candidate, code="EVALUATION_KNOWLEDGE_CONTAMINATED")
    await sql("INSERT INTO pg_temp.document_chunks VALUES (:ws,:clean,repeat('b',64))")
    await check(baseline)
    assert len(statements) == 3
    await sql("""UPDATE pg_temp.document_chunks SET normalized_content_hash=repeat('a',64)
        WHERE workspace_id=:ws AND document_revision_id=:clean""")
    await blocked(baseline, code="EVALUATION_KNOWLEDGE_CONTAMINATED")
    await sql("""DELETE FROM pg_temp.evaluation_dataset_items
        WHERE source_provenance ? 'excluded_chunk_hashes'""")
    await sql(
        """INSERT INTO pg_temp.evaluation_dataset_items VALUES
        (:ws,:v,'DEV',jsonb_build_object('excluded_document_revision_ids',
                                        jsonb_build_array(CAST(:copy AS uuid))))"""
    )
    await check(baseline, baseline)
    assert len(statements) == 3
    await blocked(baseline, candidate, code="EVALUATION_KNOWLEDGE_CONTAMINATED")
    assert len(statements) == 3
    await blocked(EvaluationExperimentVariant(workspace_id=ws, effective_knowledge_snapshots=[]))
    await sql("DELETE FROM pg_temp.knowledge_snapshot_items WHERE snapshot_id=:id", id=old)
    await blocked(baseline)
    await sql("UPDATE pg_temp.knowledge_snapshots SET workspace_id=:other WHERE id=:id", id=new)
    await blocked(candidate)
    await sql("UPDATE pg_temp.document_revisions SET workspace_id=:other WHERE id=:copy")
    await blocked(candidate)
    assert len(statements) == 2
    await sql(
        """INSERT INTO pg_temp.evaluation_dataset_items VALUES
        (:ws,:v,'DEV','{"excluded_document_revision_ids": null}')"""
    )
    await blocked(baseline)
    assert len(statements) == 1
