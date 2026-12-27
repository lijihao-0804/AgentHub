"""Protect historical revisions and materialized snapshot membership.

0004 and 0005 define the original three composite keys. Published versions
and experiments keep JSON pins independently of editable draft bindings.
Use a serialized PostgreSQL migration window: validation scans the referencing
tables, and the final swap needs short exclusive locks. No rows are modified.
Downgrading restores the old cascades for *future* parent deletions.
"""

from alembic import op

revision = "0112_knowledge_retention"
down_revision = "0111_trigger_paths"
branch_labels = None
depends_on = None


_KEYS = (
    (
        "knowledge_snapshots",
        "fk_knowledge_snapshots_knowledge_base_workspace",
        ("workspace_id", "knowledge_base_id"),
        "knowledge_bases",
        ("workspace_id", "id"),
    ),
    (
        "document_revisions",
        "fk_document_revisions_document_workspace",
        ("workspace_id", "knowledge_base_id", "document_id"),
        "documents",
        ("workspace_id", "knowledge_base_id", "id"),
    ),
    (
        "knowledge_snapshot_items",
        "fk_snapshot_items_snapshot_workspace_kb",
        ("workspace_id", "knowledge_base_id", "snapshot_id"),
        "knowledge_snapshots",
        ("workspace_id", "knowledge_base_id", "id"),
    ),
)


def _alter(table: str, clause: str) -> str:
    # Only frozen migration constants enter the template. PostgreSQL quotes
    # the actual namespace as an identifier, including for offline scripts.
    return f"EXECUTE pg_catalog.format('ALTER TABLE %1$I.{table} {clause}', target_schema);"


def _replace(expected: str, action: str) -> None:
    # The migration runs in one transaction. Bound lock waits without
    # relaxing a shorter operator-defined lock_timeout (0 means unlimited).
    op.execute("""
        SELECT pg_catalog.set_config('lock_timeout',
            LEAST(NULLIF(setting::integer, 0), 5000)::text, true)
        FROM pg_catalog.pg_settings WHERE name='lock_timeout'
    """)
    # 0004/0005 created unqualified tables in the migration's current schema.
    # Pin that namespace once; never resolve a missing table further down the path.
    statements = [
        """
        DO $guard_0112$
        DECLARE
            target_schema CONSTANT pg_catalog.name := pg_catalog.current_schema();
        BEGIN
            IF target_schema IS NULL THEN
                RAISE EXCEPTION 'No current schema for knowledge retention migration';
            END IF;
    """
    ]
    for table, name, columns, parent, target in _KEYS:
        staged = "stage_0112_" + name
        statements.append(
            _alter(
                table,
                f"ADD CONSTRAINT {staged} FOREIGN KEY({', '.join(columns)}) "
                f"REFERENCES %1$I.{parent} ({', '.join(target)}) ON DELETE {action} NOT VALID",
            )
        )
        # ADD holds the relation locks. Compare attnums against the replacement
        # rather than guessing from a name or a rendered pg_get_constraintdef.
        # An unexpected operator constraint must abort both upgrade and rollback.
        statements.append(f"""
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_constraint src
                    JOIN pg_catalog.pg_constraint dst
                      ON dst.conrelid=src.conrelid AND dst.confrelid=src.confrelid
                     AND dst.connamespace=src.connamespace
                     AND dst.conkey=src.conkey AND dst.confkey=src.confkey
                     AND dst.confmatchtype=src.confmatchtype
                     AND dst.confupdtype=src.confupdtype
                    WHERE src.conrelid=pg_catalog.format('%1$I.{table}', target_schema)
                        ::pg_catalog.regclass
                      AND src.conname='{name}' AND dst.conname='{staged}'
                      AND src.contype='f' AND dst.contype='f'
                      AND src.confdeltype='{expected}' AND src.convalidated
                      AND NOT src.condeferrable AND NOT src.condeferred
                ) THEN
                    RAISE EXCEPTION 'Unexpected knowledge retention constraint: {name}';
                END IF;
        """)
        statements.append(_alter(table, f"VALIDATE CONSTRAINT {staged}"))

    # All replacements are valid before any old constraint is dropped.
    for table, name, *_ in _KEYS:
        statements.append(_alter(table, f"DROP CONSTRAINT {name}"))
        statements.append(_alter(table, f"RENAME CONSTRAINT stage_0112_{name} TO {name}"))
    statements.append("END; $guard_0112$;")
    op.execute("\n".join(statements))


def upgrade() -> None:
    _replace("c", "RESTRICT")


def downgrade() -> None:
    _replace("r", "CASCADE")
