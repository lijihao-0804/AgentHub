"""Review L136. Offline DDL and synthetic relational checks only."""

from importlib import import_module
from io import StringIO
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from packages.control_plane.models import Workspace
from packages.knowledge.models import (
    Document,
    DocumentRevision,
    KnowledgeBase,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
)

migration = import_module("migrations.versions.0112_knowledge_retention")


def _ddl(operation):
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        dialect_opts={"paramstyle": "named"},  # Match migrations/env.py offline SQL.
        opts={"as_sql": True, "literal_binds": True, "output_buffer": output},
    )
    with Operations.context(context):
        operation()
    return " ".join(output.getvalue().split())


def test_retention_changes_only_three_history_edges_and_preserves_identity():
    directory = ScriptDirectory.from_config(Config("alembic.ini"))
    assert directory.get_revision(migration.revision).down_revision == "0111_trigger_paths"
    tables = {
        cls.__tablename__: cls.__table__
        for cls in (
            KnowledgeBase,
            Document,
            DocumentRevision,
            KnowledgeSnapshot,
            KnowledgeSnapshotItem,
        )
    }
    assert {entry[1] for entry in migration._KEYS} == {
        "fk_document_revisions_document_workspace",
        "fk_knowledge_snapshots_knowledge_base_workspace",
        "fk_snapshot_items_snapshot_workspace_kb",
    }
    for child, name, columns, parent, target in migration._KEYS:
        fk = next(k for k in tables[child].foreign_key_constraints if k.name == name)
        assert fk.ondelete == "RESTRICT"
        assert tuple(fk.column_keys) == columns
        assert tuple(f.target_fullname for f in fk.elements) == tuple(
            f"{parent}.{col}" for col in target
        )
    assert all(
        k.ondelete == "RESTRICT" for k in KnowledgeSnapshotItem.__table__.foreign_key_constraints
    )
    # Other parent/child ownership edges are intentionally unaffected.
    workspace_fk = next(iter(KnowledgeBase.__table__.foreign_key_constraints))
    assert workspace_fk.referred_table is Workspace.__table__
    assert workspace_fk.ondelete == "CASCADE"
    assert (
        next(
            k
            for k in Document.__table__.foreign_key_constraints
            if k.referred_table is KnowledgeBase.__table__
        ).ondelete
        == "CASCADE"
    )


def test_historical_fks_start_as_cascades_independently_of_current_models():
    hub = _ddl(import_module("migrations.versions.0004_m3_knowledge_hub").upgrade)
    integrity = _ddl(import_module("migrations.versions.0005_m3f_snapshot_integrity").upgrade)
    for child, name, columns, parent, target in migration._KEYS:
        sql = integrity if child == "knowledge_snapshot_items" else hub
        assert (
            f"CONSTRAINT {name} FOREIGN KEY({', '.join(columns)}) "
            f"REFERENCES {parent} ({', '.join(target)}) ON DELETE CASCADE"
        ) in sql


@pytest.mark.parametrize(
    ("operation", "expected", "action"),
    [(migration.upgrade, "c", "RESTRICT"), (migration.downgrade, "r", "CASCADE")],
)
def test_postgres_ddl_validates_all_replacements_before_swap(operation, expected, action):
    sql = _ddl(operation)
    assert sql.count("pg_catalog.current_schema()") == 1
    assert "target_schema CONSTANT pg_catalog.name := pg_catalog.current_schema()" in sql
    assert "IF target_schema IS NULL THEN RAISE EXCEPTION" in sql
    assert "public." not in sql and "%%1$I" not in sql
    assert sql.count("EXECUTE pg_catalog.format('ALTER TABLE %1$I.") == 12
    assert sql.count("', target_schema);") == 12
    assert sql.count("ADD CONSTRAINT") == sql.count("DROP CONSTRAINT") == 3
    assert sql.count("VALIDATE CONSTRAINT") == sql.count("RENAME CONSTRAINT") == 3
    assert sql.rindex("VALIDATE CONSTRAINT") < sql.index("DROP CONSTRAINT")
    assert sql.count(f"src.confdeltype='{expected}'") == 3
    assert not any(word in sql for word in ("DELETE FROM", "UPDATE ", "TRUNCATE", "DROP TABLE"))
    for child, name, columns, parent, target in migration._KEYS:
        assert (
            f"ALTER TABLE %1$I.{child} ADD CONSTRAINT stage_0112_{name} "
            f"FOREIGN KEY({', '.join(columns)}) REFERENCES %1$I.{parent} ({', '.join(target)}) "
            f"ON DELETE {action} NOT VALID"
        ) in sql
        assert f"src.conrelid=pg_catalog.format('%1$I.{child}', target_schema)" in sql
        assert f"ALTER TABLE %1$I.{child} VALIDATE CONSTRAINT stage_0112_{name}" in sql
        assert f"ALTER TABLE %1$I.{child} DROP CONSTRAINT {name}" in sql
        assert f"RENAME CONSTRAINT stage_0112_{name} TO {name}" in sql


def test_synthetic_history_preserved_without_draft_or_wiki_bindings():
    engine = sa.create_engine("sqlite://")
    ws, kb, doc, rev, snap = [uuid4() for _ in range(5)]
    scope = {"workspace_id": ws, "knowledge_base_id": kb}
    with engine.begin() as db:
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
        db.exec_driver_sql("CREATE TABLE workspaces (id CHAR(32) PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO workspaces VALUES (?)", (ws.hex,))
        for model in (
            KnowledgeBase,
            Document,
            DocumentRevision,
            KnowledgeSnapshot,
            KnowledgeSnapshotItem,
        ):
            model.__table__.create(db)
        db.execute(sa.insert(KnowledgeBase).values(id=kb, workspace_id=ws, name="synthetic"))
        db.execute(sa.insert(KnowledgeSnapshot).values(id=snap, content_hash="a" * 64, **scope))

        def blocked(model, identity):
            with pytest.raises(sa.exc.IntegrityError, match="FOREIGN KEY"):
                with db.begin_nested():
                    db.execute(sa.delete(model).where(model.id == identity))

        blocked(KnowledgeBase, kb)  # A header can have empty membership.
        db.execute(sa.insert(Document).values(id=doc, name="v1", **scope))
        db.execute(
            sa.insert(DocumentRevision).values(
                id=rev,
                document_id=doc,
                revision_number=1,
                original_filename="v1.txt",
                blob_key="local",
                media_type="text/plain",
                file_size=10,
                lifecycle_status="RETIRED",
                ingestion_status="READY",
                **scope,
            )
        )
        blocked(Document, doc)  # No pin yet, still listed as a historical revision.
        db.execute(
            sa.insert(KnowledgeSnapshotItem).values(
                snapshot_id=snap, document_id=doc, document_revision_id=rev, **scope
            )
        )
        blocked(KnowledgeSnapshot, snap)
        blocked(DocumentRevision, rev)
        blocked(KnowledgeBase, kb)
        assert db.scalar(sa.select(KnowledgeSnapshotItem.document_revision_id)) == rev
        assert db.scalar(sa.select(DocumentRevision.lifecycle_status)) == "RETIRED"
    engine.dispose()
