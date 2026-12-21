"""Opt-in 0097 round trip. Never accepts a database target."""

import os
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError

from packages.agent_runtime.models import AgentRun
from packages.core.config.settings import get_settings
from packages.evaluation.models import EvaluationExperimentCaseResult
from packages.evaluation.online.terminal import _eligible_runs
from packages.evaluation.policy.binding import linked_experiment
from scripts.benchmark_run_metrics import ROOT, disposable_database

OLD = "0096_metrics_update_guard"
NEW = "0097_eval_case_agent_run"
TABLE = "evaluation_experiment_case_results"
INDEX = "ix_evaluation_case_results_workspace_agent_run"
W = UUID(int=1)


def nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from nodes(child)


def explain(conn, name, sql, indexed):
    timings = []
    for _ in range(5):
        result = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql).fetchone()[0][0]
        timings.append(result["Execution Time"])
    plan = result["Plan"]
    scans = [n for n in nodes(plan) if n.get("Relation Name") == TABLE]
    print(
        name,
        "median_ms",
        sorted(timings)[2],
        "local_blocks",
        plan["Local Hit Blocks"] + plan["Local Read Blocks"],
        "case_scans",
        [(n["Node Type"], n.get("Index Name"), n.get("Rows Removed by Filter", 0)) for n in scans],
    )
    if name == "exclude":
        # Merge anti joins can use the index order with only workspace_id in Index Cond.
        assert any("workspace_id_agent_run_id" in n.get("Index Name", "") for n in scans) == indexed
    if name == "miss":
        assert any("agent_run_id" in n.get("Index Cond", "") for n in scans) == indexed
    if name == "miss" and not indexed:
        assert any(n.get("Rows Removed by Filter", 0) >= 100000 for n in scans)
    return conn.execute(sql).fetchall()


class Capture:
    async def execute(self, statement):
        self.sql = str(
            statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        return self

    def all(self):
        return []


def test_index_contract():
    index = next(i for i in EvaluationExperimentCaseResult.__table__.indexes if i.name == INDEX)
    assert list(index.columns.keys()) == ["workspace_id", "agent_run_id"]
    assert not index.unique
    assert str(index.dialect_options["postgresql"]["where"]) == "agent_run_id IS NOT NULL"


@pytest.mark.asyncio
async def test_origin_index_roundtrip(monkeypatch, tmp_path):
    if os.getenv("ORIGIN_INDEX_LOCAL_PG") != "1":
        pytest.skip("requires local disposable PostgreSQL opt-in")
    queries = {}
    for name, value in (("miss", 0), ("hit", 2), ("ambiguous", 3)):
        capture = Capture()
        await linked_experiment(capture, workspace_id=W, agent_run_id=UUID(int=value))
        queries[name] = capture.sql
    eligible = select(AgentRun.id).where(*_eligible_runs(W)).order_by(AgentRun.id)
    queries["exclude"] = str(
        eligible.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert TABLE in queries["exclude"]
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "migrations").replace("%", "%%"))
    with disposable_database(concurrent=True) as url:
        monkeypatch.chdir(tmp_path)
        for key in list(os.environ):
            if key.upper().startswith(("AGENTHUB_", "PG")):
                monkeypatch.delenv(key)
        monkeypatch.setenv("AGENTHUB_DATABASE_URL", url)
        get_settings.cache_clear()
        try:
            assert get_settings().database_url == url
            command.upgrade(cfg, OLD)
            with psycopg.connect(url.replace("+asyncpg", ""), autocommit=True) as conn:
                check_roundtrip(conn, cfg, queries)
        finally:
            get_settings.cache_clear()


def check_roundtrip(conn, cfg, queries):
    # Shadow parent rows and cases on this connection only. LIKE copies the
    # actual migrated indexes and constraints except foreign keys.
    conn.execute(f"""CREATE TEMP TABLE evaluation_experiments AS
        SELECT '{W}'::uuid workspace_id,'{W}'::uuid id,NULL::uuid execution_policy_version_id""")
    conn.execute(f"""CREATE TEMP TABLE evaluation_experiment_runs AS
        SELECT *, '{W}'::uuid experiment_id FROM evaluation_experiments""")
    conn.execute("ANALYZE evaluation_experiments")
    conn.execute("ANALYZE evaluation_experiment_runs")
    conn.execute(f"""CREATE TEMP TABLE fixture AS
        SELECT gen_random_uuid() id,'{W}'::uuid workspace_id, '{W}'::uuid experiment_run_id,
        '{W}'::uuid experiment_variant_id, gen_random_uuid() dataset_item_id,
        0 repetition_index, n::text case_execution_key,
        CASE WHEN n%5=0 THEN NULL WHEN n=4 THEN '{UUID(int=3)}'::uuid
             ELSE lpad(to_hex(n),32,'0')::uuid END agent_run_id
        FROM generate_series(1,100000) n""")
    conn.execute(f"""CREATE TEMP TABLE agent_runs AS SELECT lpad(to_hex(n),32,'0')::uuid id,
        '{W}'::uuid workspace_id, '{W}'::uuid thread_id, now() completed_at, 'SUCCEEDED' status
        FROM generate_series(0,99) n""")
    conn.execute("ANALYZE agent_runs")
    baseline = None
    for phase, revision in [("before", OLD), ("upgrade", NEW), ("rollback", OLD), ("reapply", NEW)]:
        if phase == "upgrade":
            with conn.transaction(), patch.dict(os.environ, PGOPTIONS="-c lock_timeout=300ms"):
                conn.execute(f"LOCK TABLE public.{TABLE} IN ROW EXCLUSIVE MODE")
                with pytest.raises(DBAPIError) as exc:
                    command.upgrade(cfg, NEW)
                assert exc.value.orig.sqlstate == "55P03"
                assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (OLD,)
                assert conn.execute("SELECT to_regclass(%s)", (INDEX,)).fetchone() == (None,)
                print("writer lock timeout 55P03, clean rollback")
        if phase == "rollback":
            command.downgrade(cfg, OLD)
        elif revision == NEW:
            command.upgrade(cfg, NEW)
        print(phase)
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)
        definition = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname='public' "
            "AND tablename=%s AND indexname=%s",
            (TABLE, INDEX),
        ).fetchone()
        if revision == NEW:
            assert "(workspace_id, agent_run_id) WHERE (agent_run_id IS NOT NULL)" in definition[0]
        else:
            assert definition is None
        conn.execute(f"CREATE TEMP TABLE {TABLE} (LIKE public.{TABLE} INCLUDING ALL)")
        conn.execute(f"""INSERT INTO {TABLE} (id,workspace_id,experiment_run_id,
            experiment_variant_id,dataset_item_id,repetition_index,case_execution_key,
            agent_run_id) SELECT * FROM fixture""")
        conn.execute(f"ANALYZE {TABLE}")
        results = {name: explain(conn, name, sql, revision == NEW) for name, sql in queries.items()}
        assert [len(rows) for rows in results.values()] == [0, 1, 2, 21]
        assert results["exclude"] == [(UUID(int=n),) for n in range(100) if n % 5 == 0 or n == 4]
        results["ambiguous"].sort()
        if baseline is None:
            baseline = results
        assert results == baseline
        conn.execute(f"DROP TABLE pg_temp.{TABLE}")
