"""Review 27 L142. Offline migration checks, without a database or a service."""

import hashlib
import re
from collections import defaultdict
from importlib import import_module
from io import StringIO

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import dialect

migration = import_module("migrations.versions.0111_trigger_paths")


def _render(operation, engine="postgresql"):
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name=engine,
        dialect_opts={"paramstyle": "named"},
        opts={"as_sql": True, "literal_binds": True, "output_buffer": output},
    )
    with Operations.context(context):
        operation()
    return output.getvalue()


def test_allowlist_matches_final_rendered_bodies_and_all_trigger_bindings():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    historical = scripts.walk_revisions("0032_wiki", "0082_workspace_governance")
    bodies = {}
    bindings = defaultdict(list)
    for revision in reversed(list(historical)):
        if int(revision.revision[:4]) not in (32, 33, 41, 42, 43, 44, 45, 46, 47, 51, 53, 82):
            continue
        sql = _render(revision.module.upgrade)
        # Preserve whitespace exactly between the dollar quotes. 0043 supersedes 0041.
        for name, body in re.findall(
            r"CREATE (?:OR REPLACE )?FUNCTION\s+(\w+)\(\)\s+RETURNS trigger"
            r"\s+LANGUAGE plpgsql AS \$\$(.*?)\$\$",
            sql,
            re.I | re.S,
        ):
            bodies[name] = hashlib.sha256(body.encode("utf-8")).hexdigest()
        for trigger, table, name in re.findall(
            r"CREATE (?:CONSTRAINT )?TRIGGER\s+(\w+)\s+[^;]+?\sON\s+(\w+)"
            r"[^;]+?EXECUTE FUNCTION\s+(\w+)\(\)",
            sql,
            re.I | re.S,
        ):
            bindings[name].append(f"{table}.{trigger}")
    assert len(bodies) == 30
    assert sum(map(len, bindings.values())) == 38
    assert set(bodies) == set(bindings)
    assert len(bindings["summary_review_reject_change"]) == 8
    assert len(bindings["wiki_guard_extraction"]) == 2
    assert migration._MANAGED == {
        key: (body, tuple(sorted(bindings[key]))) for key, body in bodies.items()
    }


def test_read_only_preflight_is_explicit_and_scope_bound():
    sql = migration.preflight_sql()
    assert not text(sql).compile(dialect=dialect()).params
    assert not re.search(r"\b(ALTER|DROP|INSERT|UPDATE|DELETE|EXECUTE|LOCK)\b", sql, re.I)
    assert "invalidate_run_metrics_hourly" not in sql
    for name, (digest, links) in migration._MANAGED.items():
        assert re.fullmatch("[a-z_]+", name)
        assert sql.count(f"('{name}', '{digest}', ARRAY[") == 1
        for link in links:
            assert re.fullmatch(r"[a-z_]+\.[a-z_]+", link)
            assert sql.count(f"'{link}'") == 1
    for clause in (
        "pg_catalog.current_schema() IS DISTINCT FROM 'public'",
        "n.nspname='public'",
        "p.pronamespace=n.oid AND p.proname=m.name AND p.pronargs=0",
        "p.oid IS NULL THEN 'absent'",
        "p.prokind <> 'f' OR p.proretset OR p.prosecdef",
        "p.prorettype <> 'pg_catalog.trigger'::pg_catalog.regtype",
        "lanname='plpgsql'",
        "d.objid=p.oid AND d.deptype IN ('e', 'x')",
        "pg_catalog.unnest(p.proconfig)",
        "pg_catalog.lower(pg_catalog.split_part(cfg.setting, '=', 1)) = 'search_path'",
        "THEN 'configured'",
        "IS DISTINCT FROM m.digest THEN 'changed_body'",
        "r.relnamespace=p.pronamespace AND r.relpersistence='p'",
        "t.tgfoid=p.oid",
        "IS DISTINCT FROM m.bindings THEN 'changed_bindings'",
    ):
        assert clause in sql


def test_only_eligible_zero_argument_functions_get_the_fixed_path():
    sql = _render(migration.upgrade)
    assert migration.preflight_sql() in sql
    assert sql.count("ALTER FUNCTION") == sql.count("EXECUTE ") == 1
    assert "IF target.decision = 'pin' THEN" in sql
    assert "ALTER FUNCTION public.%I() SET search_path TO pg_catalog, public, pg_temp" in sql
    assert not re.search(r"\b(RESET|LOCK|CREATE|DROP|ALTER TABLE|SET LOCAL)\b", sql, re.I)


def test_downgrade_cannot_reset_same_or_subsequently_changed_operator_path():
    assert _render(migration.downgrade) == ""
    assert _render(migration.upgrade, "sqlite") == ""
    assert _render(migration.downgrade, "sqlite") == ""
