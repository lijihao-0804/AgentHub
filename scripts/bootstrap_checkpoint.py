"""Explicitly bootstrap the framework-owned LangGraph checkpoint schema.

This is intentionally separate from Alembic and from API startup. Run it once for a
deployment after the AgentHub business migrations have completed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg

# Keep the documented `python scripts/bootstrap_checkpoint.py` invocation importable.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.core.config.settings import get_settings


def checkpoint_dsn(database_url: str) -> str:
    """Route PostgresSaver's unqualified tables to its framework-owned schema."""
    sync_url = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    sync_url = sync_url.replace("postgresql+psycopg://", "postgresql://", 1)
    parts = urlsplit(sync_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["options"] = "-csearch_path=langgraph_checkpoint,public"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _checkpoint_guards(connection: psycopg.Connection) -> None:
    """Guard framework data with the same activation switch as AgentRun."""
    # PostgresSaver's namespace is shared. Never infer a tenant from the
    # submitted graph config. The second segment must equal the verified GUC.
    predicate = """
        EXISTS (SELECT FROM pg_catalog.pg_class
          WHERE oid = pg_catalog.to_regclass('public.agent_runs') AND NOT relrowsecurity)
        OR current_user = 'agenthub_worker'
        OR (current_user = 'agenthub_workspace'
            AND split_part(thread_id, ':', 1) = 'agenthub'
            AND split_part(thread_id, ':', 2) <> ''
            AND split_part(thread_id, ':', 2) = current_setting('app.workspace_id', true)
            AND split_part(thread_id, ':', 3) <> '')
    """
    with connection.transaction():
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            name = f"langgraph_checkpoint.{table}"
            # Bootstrap is operator-owned. Do not replace third-party policies.
            existing = connection.execute(
                "SELECT polname FROM pg_policy WHERE polrelid=%s::regclass", (name,)
            ).fetchall()
            if any(row[0] not in {"ah_checkpoint", "ah_checkpoint_access"} for row in existing):
                raise RuntimeError(f"Unmanaged checkpoint policies on {name}")
            connection.execute(f"DROP POLICY IF EXISTS ah_checkpoint ON {name}")
            connection.execute(f"DROP POLICY IF EXISTS ah_checkpoint_access ON {name}")
            connection.execute(f"CREATE POLICY ah_checkpoint_access ON {name} USING (true)")
            connection.execute(f"""CREATE POLICY ah_checkpoint ON {name} AS RESTRICTIVE
                                 USING ({predicate}) WITH CHECK ({predicate})""")
            # Compare against the owner-installed expression on every role check.
            connection.execute(f"""
                DO $$ DECLARE marker text; BEGIN
                    SELECT md5(pg_get_expr(polqual,polrelid) || '|' ||
                               pg_get_expr(polwithcheck,polrelid))
                      INTO STRICT marker FROM pg_catalog.pg_policy
                     WHERE polrelid='{name}'::regclass AND polname='ah_checkpoint';
                    EXECUTE format('COMMENT ON POLICY ah_checkpoint ON {name} IS %L',marker);
                END $$""")
            connection.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            connection.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")


def bootstrap(database_url: str) -> None:
    sync_database_url = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    sync_database_url = sync_database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(sync_database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("CREATE SCHEMA IF NOT EXISTS langgraph_checkpoint")
        connection.commit()

    try:
        from langgraph.checkpoint.postgres import PostgresSaver
    except ImportError as exc:
        raise RuntimeError(
            "langgraph-checkpoint-postgres is required; run `uv sync` before bootstrapping."
        ) from exc

    with PostgresSaver.from_conn_string(checkpoint_dsn(database_url)) as checkpointer:
        checkpointer.setup()
    with psycopg.connect(sync_database_url) as connection:
        _checkpoint_guards(connection)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=get_settings().database_sync_url)
    args = parser.parse_args()
    bootstrap(args.database_url)
    print("LangGraph checkpoint schema bootstrapped in langgraph_checkpoint.")


if __name__ == "__main__":
    main()
