"""L136 PostgreSQL acceptance. Only synthetic rows or a dedicated loopback test DB."""

import asyncio
import os
from importlib import import_module
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.publish import AgentPublishService
from packages.control_plane.product_control_plane import ProductControlPlaneService
from packages.core.database import create_database
from packages.knowledge.models import (
    Document,
    DocumentRevision,
    KnowledgeBase,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
)
from packages.knowledge.snapshots import KnowledgeSnapshotService
from tests.integration.test_auxiliary_run_step_migration import _migrate
from tests.integration.test_m4a_publish import (
    TEST_DATABASE_URL,
    create_base,
    db_factory,
    migrated_database,
)
from tests.support.disposable_postgres import private_postgres

__all__ = ["db_factory", "migrated_database"]
pytestmark = pytest.mark.integration
ADMIN = os.environ.get("AGENTHUB_TEST_ADMIN_DATABASE_URL", "").strip()
OLD, NEW = "0111_trigger_paths", "0112_knowledge_retention"


async def _blocked(session, model, row_id):
    with pytest.raises(sa.exc.IntegrityError) as denied:
        async with session.begin_nested():
            await session.execute(model.__table__.delete().where(model.id == row_id))
    assert denied.value.orig.sqlstate in {"23503", "23001"}


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="Isolated PostgreSQL test URL required")
@pytest.mark.asyncio
async def test_published_pin_survives_draft_unbind_and_parent_removal_attempts(db_factory):
    # The service methods commit internally. Confine their commits to savepoints.
    async with db_factory.kw["bind"].connect() as conn:
        outer = await conn.begin()
        try:
            async with AsyncSession(
                conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
            ) as session:
                base = await create_base(session, f"keep-{uuid4().hex[:12]}")
                context, kb, pin = base["context"], base["knowledge_base_id"], base["snapshot"]
                service = AgentPublishService()
                agent = await service.create_draft(
                    session,
                    context,
                    name="Retention fixture",
                    system_prompt="Answer using the supplied evidence.",
                    model_profile_id=base["profile_id"],
                )
                drafts = ProductControlPlaneService()
                await drafts.replace_knowledge_bindings(
                    session,
                    context,
                    agent.id,
                    [
                        {
                            "knowledge_base_id": kb,
                            "binding_mode": "PINNED",
                            "snapshot_id": pin.snapshot_id,
                        }
                    ],
                )
                version = await service.publish(session, context, agent.id)
                assert await drafts.replace_knowledge_bindings(session, context, agent.id, []) == []
                member = (
                    await session.execute(
                        sa.select(
                            KnowledgeSnapshotItem.document_id,
                            KnowledgeSnapshotItem.document_revision_id,
                        ).where(KnowledgeSnapshotItem.snapshot_id == pin.snapshot_id)
                    )
                ).one()
                await _blocked(session, KnowledgeSnapshot, pin.snapshot_id)
                await _blocked(session, KnowledgeBase, kb)
                await _blocked(session, Document, member.document_id)
                await _blocked(session, DocumentRevision, member.document_revision_id)
                stored = await session.get(AgentVersion, version.id, populate_existing=True)
                assert stored.resolved_spec["retrieval"]["knowledge_bindings"] == [
                    {
                        "knowledge_base_id": str(kb),
                        "binding_mode": "PINNED",
                        "snapshot_id": str(pin.snapshot_id),
                        "snapshot_hash": pin.content_hash,
                    }
                ]
                resolved = await KnowledgeSnapshotService().resolve_snapshot(
                    session, context, kb, pin.snapshot_id
                )
                assert resolved.item_count == 1 and resolved.content_hash == pin.content_hash

                # Independently exercise the two guards with no draft or member FK.
                loose = await create_base(
                    session, f"rev-{uuid4().hex[:12]}", materialize_snapshot=False
                )
                revision = await session.scalar(
                    sa.select(DocumentRevision).where(
                        DocumentRevision.knowledge_base_id == loose["knowledge_base_id"]
                    )
                )
                revision.lifecycle_status = "RETIRED"
                await session.flush()
                await _blocked(session, Document, revision.document_id)
                empty_kb = KnowledgeBase(workspace_id=base["workspace_id"], name="Empty fixture")
                session.add(empty_kb)
                await session.flush()
                empty = await KnowledgeSnapshotService().create_current_snapshot(
                    session, context, empty_kb.id
                )
                assert empty.item_count == 0
                await _blocked(session, KnowledgeBase, empty_kb.id)
                assert await session.get(KnowledgeSnapshot, empty.snapshot_id) is not None
        finally:
            await outer.rollback()


async def _seed(url):
    engine, factory = create_database(url.set(drivername="postgresql+asyncpg"))
    try:
        async with factory() as session:
            await create_base(session, f"ddl-{uuid4().hex[:12]}")
            await session.commit()
    finally:
        await engine.dispose()


def _state(db, version, action):
    with db.connect() as conn:
        assert conn.scalar(sa.text("SELECT version_num FROM alembic_version")) == version
        rows = conn.execute(
            sa.text("""
            SELECT conname, confdeltype::text, convalidated FROM pg_catalog.pg_constraint
            WHERE connamespace='public'::regnamespace AND (
                conname LIKE 'stage_0112_%' OR conname IN (
                    'fk_knowledge_snapshots_knowledge_base_workspace',
                    'fk_document_revisions_document_workspace',
                    'fk_snapshot_items_snapshot_workspace_kb'))
        """)
        ).all()
        assert len(rows) == 3 and all(r[1:] == (action, True) for r in rows)
        return tuple(
            conn.scalar(sa.text(f"SELECT jsonb_agg(to_jsonb(t)) FROM public.{table} t"))
            for table in (
                "knowledge_bases",
                "documents",
                "document_revisions",
                "knowledge_snapshots",
                "knowledge_snapshot_items",
            )
        )


def _check_isolated_schema(conn):
    """Replay the original FK definitions while public is already at 0112."""
    revision = import_module(f"migrations.versions.{NEW}")
    names = {key[1] for key in revision._KEYS}

    def constraint_ids(namespace, action):
        rows = conn.execute(
            sa.text("""
                SELECT fk.oid, fk.conname, fk.confdeltype::text, fk.convalidated,
                       parent.relnamespace = ns.oid
                FROM pg_catalog.pg_constraint fk
                JOIN pg_catalog.pg_namespace ns ON ns.oid = fk.connamespace
                JOIN pg_catalog.pg_class parent ON parent.oid = fk.confrelid
                WHERE ns.nspname = :namespace AND (
                    fk.conname::text = ANY(CAST(:names AS text[]))
                    OR fk.conname LIKE 'stage_0112_%')
            """),
            {"namespace": namespace, "names": sorted(names)},
        ).all()
        assert {row[1] for row in rows} == names and len(rows) == 3
        assert all(row[2:] == (action, True, True) for row in rows)
        return {row[1]: row[0] for row in rows}

    original = constraint_ids("public", "r")
    schema = """Review "M1".O'Brien"""
    conn.execute(sa.schema.CreateSchema(schema))
    conn.execute(
        sa.text("""
            SELECT pg_catalog.set_config(
                'search_path', pg_catalog.quote_ident(:schema) || ', public', true)
        """),
        {"schema": schema},
    )
    assert conn.scalar(sa.text("SELECT pg_catalog.current_schema()")) == schema
    conn.exec_driver_sql("CREATE TABLE workspaces (id uuid PRIMARY KEY)")
    with Operations.context(MigrationContext.configure(conn)):
        import_module("migrations.versions.0004_m3_knowledge_hub").upgrade()
        import_module("migrations.versions.0005_m3f_snapshot_integrity").upgrade()
        constraint_ids(schema, "c")
        for change, action in (
            (revision.upgrade, "r"),
            (revision.downgrade, "c"),
            (revision.upgrade, "r"),
        ):
            change()
            constraint_ids(schema, action)
            assert constraint_ids("public", "r") == original

        # An already-RESTRICT target is still drift, even in a private schema.
        with pytest.raises(sa.exc.DBAPIError, match="Unexpected knowledge retention constraint"):
            with conn.begin_nested():
                revision.upgrade()
        constraint_ids(schema, "r")
        assert constraint_ids("public", "r") == original


@pytest.mark.skipif(not ADMIN, reason="Isolated loopback migration admin URL required")
def test_upgrade_rollback_preserve_seed_and_reject_unexpected_constraint():
    with private_postgres(ADMIN) as url:
        _migrate(url, OLD)
        asyncio.run(_seed(url))
        db = sa.create_engine(url)
        try:
            before = _state(db, OLD, "c")
            assert all(len(rows) == 1 for rows in before)
            # Exercise rollback of prior staged FKs on a schema mismatch.
            original = "fk_snapshot_items_snapshot_workspace_kb"
            rename = "ALTER TABLE public.knowledge_snapshot_items RENAME CONSTRAINT "
            with db.begin() as conn:
                conn.exec_driver_sql(rename + original + " TO fixture_override")
            with pytest.raises(
                sa.exc.DBAPIError, match="Unexpected knowledge retention constraint"
            ):
                _migrate(url, NEW)
            with db.begin() as conn:
                conn.exec_driver_sql(rename + "fixture_override TO " + original)
            assert _state(db, OLD, "c") == before
            _migrate(url, NEW)
            assert _state(db, NEW, "r") == before
            with db.connect() as conn:
                _check_isolated_schema(conn)
            _migrate(url, OLD, downgrade=True)
            assert _state(db, OLD, "c") == before
            _migrate(url, NEW)
            assert _state(db, NEW, "r") == before
        finally:
            db.dispose()
