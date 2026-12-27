"""Run with AGENTHUB_TEST_RLS_DOCKER=1. Never consume a configured database URL."""

import asyncio
import os
import secrets
import subprocess
import sys
import time
from importlib import import_module
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Depends, FastAPI

from apps.api import knowledge_dependencies as auth
from apps.api import workspace_rls as api
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext, WorkspaceExecutionContext
from packages.core.workspace_rls import bind_workspace_session, set_enforcement, workspace_scope

A, B, USER, ORG = uuid4(), uuid4(), uuid4(), uuid4()
ROWS = sa.text("SELECT value FROM probes.agent_runs")
migration = import_module("migrations.versions.0091_workspace_rls")
pytestmark = pytest.mark.skipif(
    os.getenv("AGENTHUB_TEST_RLS_DOCKER") != "1", reason="requires local Docker postgres:16-alpine"
)


def docker(*args):
    return subprocess.check_output(
        ["docker", "--context", "desktop-linux", *args], text=True
    ).strip()


@pytest.fixture(scope="module")
def cluster():
    password = secrets.token_hex(20)
    container = docker(
        "run",
        "--rm",
        "--pull=never",
        "-d",
        "-p",
        "127.0.0.1::5432",
        "-e",
        f"POSTGRES_PASSWORD={password}",
        "postgres:16-alpine",
    )
    try:
        port = docker("port", container, "5432/tcp").split(":")[-1]
        url = f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{port}/postgres"
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        for _ in range(60):
            try:
                with engine.connect():
                    break
            except sa.exc.OperationalError:
                time.sleep(0.5)
        else:
            pytest.fail("isolated PostgreSQL did not start")

        def migrate(*args):
            subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                env=dict(os.environ, AGENTHUB_DATABASE_URL=url),
                check=True,
            )

        migrate("upgrade", migration.revision)
        with engine.begin() as conn:
            for role in ("agenthub_workspace", "agenthub_worker", "agenthub_control", "other"):
                conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
            tables = set(
                conn.scalars(sa.text("SELECT tablename FROM pg_tables WHERE schemaname='public'"))
            )
            assert {t for t in tables if t.startswith("evaluation_")} == {
                t for t in migration.TABLES if t.startswith("evaluation_")
            }
            assert not conn.scalar(sa.text("SELECT count(*) FROM pg_class WHERE relrowsecurity"))
        migrate("downgrade", migration.down_revision)
        with engine.begin() as conn:
            assert not conn.scalar(sa.text("SELECT count(*) FROM pg_policy"))
        migrate("-x", "workspace_rls=enable", "upgrade", migration.revision)
        with engine.begin() as conn:
            assert conn.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_class WHERE relrowsecurity AND relforcerowsecurity"
                )
            ) == len(migration.TABLES)
            conn.exec_driver_sql(
                f"INSERT INTO users(id,email,normalized_email,password_hash) "
                f"VALUES ('{USER}', 'test@example.org', 'test@example.org', 'unused')"
            )
            conn.exec_driver_sql(
                f"INSERT INTO organizations(id,name,created_by) VALUES ('{ORG}', 'test', '{USER}')"
            )
            conn.exec_driver_sql(
                f"INSERT INTO organization_memberships(organization_id,user_id,role) "
                f"VALUES ('{ORG}','{USER}','MEMBER')"
            )
            for number, wid in enumerate((A, B), start=1):
                conn.exec_driver_sql(
                    f"INSERT INTO workspaces(id,name,organization_id) "
                    f"VALUES ('{wid}', 'test', '{ORG}')"
                )
                conn.exec_driver_sql(
                    f"INSERT INTO workspace_memberships(workspace_id,user_id,role) "
                    f"VALUES ('{wid}','{USER}','VIEWER')"
                )
                conn.exec_driver_sql(
                    f"INSERT INTO evaluation_datasets(id,workspace_id,name,created_by) "
                    f"VALUES ('{uuid4()}','{wid}','{number}','{USER}')"
                )
            conn.exec_driver_sql(
                "GRANT SELECT ON users, workspaces, organization_memberships,"
                "workspace_memberships,"
                "evaluation_datasets TO agenthub_workspace"
            )
            conn.exec_driver_sql(
                "GRANT INSERT, SELECT(created_at) ON audit_logs TO agenthub_workspace"
            )
            # Exercise all policies on small identical tables without business FKs.
            conn.exec_driver_sql("CREATE SCHEMA probes")
            conn.exec_driver_sql("SET LOCAL search_path = probes")
            for table in migration.TABLES:
                conn.exec_driver_sql(f"CREATE TABLE {table}(workspace_id uuid, value int)")
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA probes TO PUBLIC")
            conn.exec_driver_sql(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA probes TO PUBLIC"
            )

            with (
                Operations.context(MigrationContext.configure(conn)),
                patch.object(
                    migration.context, "get_x_argument", return_value={"workspace_rls": "enable"}
                ),
            ):
                migration.upgrade()
            conn.exec_driver_sql(f"INSERT INTO agent_runs VALUES ('{A}',1), ('{B}',2)")
        # Keep the activation/rollback assertions specific to 0091, then
        # exercise API and worker roles on the schema actually deployed today.
        migrate("upgrade", "head")
        from scripts.bootstrap_checkpoint import bootstrap

        bootstrap(url)
        try:
            yield engine, url.replace("//postgres:", "//agenthub_workspace:")
        finally:
            engine.dispose()
    finally:
        docker("rm", "-f", container)


def test_hourly_groups_inherit_active_run_scope(cluster):
    engine, _ = cluster
    with engine.begin() as conn:
        conn.exec_driver_sql("GRANT SELECT ON run_metrics_hourly TO agenthub_workspace")
        for workspace in (A, B):
            conn.execute(
                sa.text("""
                    INSERT INTO run_metrics_hourly
                        (workspace_id, hour_start, runs, succeeded, failed, cancelled,
                         needs_attention, token_count, input_count, output_count, cached_count,
                         cache_hits, cache_prompt, cache_samples, cost_count, successful_cost_count,
                         estimated_count, exact_count)
                    VALUES (:workspace, now(), 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
                """),
                {"workspace": workspace},
            )
        conn.exec_driver_sql("SET LOCAL ROLE agenthub_workspace")
        rows = sa.text("SELECT workspace_id FROM run_metrics_hourly")
        assert not conn.scalars(rows).all()
        for workspace in (A, B):
            conn.execute(
                sa.text("SELECT set_config('app.workspace_id', :id, true)"),
                {"id": str(workspace)},
            )
            assert conn.scalars(rows).all() == [workspace]


def test_policies(cluster):
    engine, _ = cluster
    a, b = A, B
    with engine.begin() as conn:
        conn.exec_driver_sql("SET LOCAL search_path = probes")
        conn.exec_driver_sql("TRUNCATE agent_runs")
        conn.exec_driver_sql("CREATE POLICY unrelated ON agent_runs USING (true)")
        for table in migration.TABLES:
            conn.exec_driver_sql(f"INSERT INTO {table} VALUES ('{a}',1), ('{b}',2)")
        for role, count in (
            ("other", 0),
            ("agenthub_worker", 2),
            ("agenthub_control", 2),
            ("agenthub_workspace", 0),
        ):
            conn.exec_driver_sql(f"SET LOCAL ROLE {role}")
            for table in migration.TABLES:
                assert conn.scalar(sa.text(f"SELECT count(*) FROM {table}")) == count
        conn.execute(sa.text("SELECT set_config('app.workspace_id', :id, true)"), {"id": str(a)})
        for table in migration.TABLES:
            assert conn.scalars(sa.text(f"SELECT value FROM {table}")).all() == [1]
            assert conn.execute(sa.text(f"UPDATE {table} SET value=3")).rowcount == 1
            for stmt in (
                f"INSERT INTO {table} VALUES ('{b}',4)",
                f"UPDATE {table} SET workspace_id='{b}'",
            ):
                with pytest.raises(sa.exc.DBAPIError) as exc, conn.begin_nested():
                    conn.exec_driver_sql(stmt)
                assert exc.value.orig.sqlstate == "42501"
            assert conn.execute(sa.text(f"DELETE FROM {table}")).rowcount == 1
            conn.exec_driver_sql(f"INSERT INTO {table} VALUES ('{a}',1)")


def verified(wid):
    return WorkspaceExecutionContext(
        workspace_id=str(wid),
        organization=dict(
            organization_id=str(uuid4()),
            org_role="MEMBER",
            principal=dict(request_id="test", trace_id="test", user_id=str(uuid4())),
        ),
    )


@pytest.mark.asyncio
async def test_worker_transactions(cluster):
    _, url = cluster
    engine, factory = create_database(url, workspace_rls=True, pool_size=1, max_overflow=0)
    try:
        async with factory() as session:
            assert (await session.scalars(ROWS)).all() == []
            with workspace_scope(verified(A)):
                await bind_workspace_session(session)
                assert (await session.scalars(ROWS)).all() == [1]
                await session.commit()
                assert (await session.scalars(ROWS)).all() == [1]
                await session.rollback()
                assert (await session.scalars(ROWS)).all() == [1]
                with pytest.raises(RuntimeError, match="switch"), workspace_scope(verified(B)):
                    pass
            with pytest.raises(RuntimeError, match="reuse"):
                await session.execute(ROWS)
            await session.rollback()
            with pytest.raises(RuntimeError, match="reuse"):
                await session.execute(ROWS)
        async with engine.connect() as conn:
            assert not await conn.scalar(
                sa.text("SELECT current_setting('app.workspace_id', true)")
            )

        async def job(wid):
            with workspace_scope(verified(wid)):
                await asyncio.sleep(0)
                async with factory() as session:
                    return (await session.scalars(ROWS)).all()

        assert await asyncio.gather(job(A), job(B)) == [[1], [2]]
        async with factory() as session:
            assert (await session.scalars(ROWS)).all() == []
            with pytest.raises(sa.exc.DBAPIError):
                await session.execute(sa.text(f"INSERT INTO probes.agent_runs VALUES ('{A}', 3)"))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_privileged_dsn_rejected(cluster):
    _, url = cluster
    engine, factory = create_database(
        url.replace("//agenthub_workspace:", "//agenthub_worker:"), workspace_rls=True
    )
    try:
        async with factory() as session:
            with pytest.raises(RuntimeError, match="unprivileged"):
                await session.execute(ROWS)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_api(cluster, monkeypatch):
    _, url = cluster
    engine, factory = create_database(url, workspace_rls=True)
    app = FastAPI()
    app.state.db_session_factory = factory
    api.install_workspace_rls(app)

    async def principal():
        return PrincipalContext(request_id="test", trace_id="test", user_id=str(USER))

    app.dependency_overrides[api.get_current_principal] = principal

    async def authenticate(request, session):
        return await principal()

    monkeypatch.setattr(auth, "get_current_principal", authenticate)
    datasets = sa.text("SELECT CAST(name AS integer) FROM evaluation_datasets")

    shared = Depends(auth.get_workspace_context)
    db = Depends(api.get_db_session)
    stream = Depends(auth.get_agent_run_workspace_context)
    query = Depends(auth.get_query_workspace_context)

    @app.get("/shared/{workspace_id}")
    async def shared_route(context=shared, session=db):
        return (await session.scalars(datasets)).all()

    @app.get("/stream/{workspace_id}")
    async def stream_route(context=stream):
        from starlette.responses import StreamingResponse

        async def body():
            async with factory() as session:
                yield str((await session.scalars(datasets)).all())

        return StreamingResponse(body())

    @app.post("/query")
    async def query_route(context=query):
        async with factory() as session:
            return (await session.scalars(datasets)).all()

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            with pytest.raises(AgentHubError) as denied:
                await client.get(f"/shared/{uuid4()}")
            assert denied.value.status_code == 404
            assert (await client.get(f"/shared/{A}")).json() == [1]
            assert (await client.get(f"/stream/{B}")).json() == [2]
            assert (
                await client.post(
                    "/query",
                    json={
                        "workspace_id": str(A),
                        "knowledge_base_id": str(uuid4()),
                        "knowledge_snapshot_id": str(uuid4()),
                        "model_profile_id": str(uuid4()),
                        "query": "hello",
                    },
                )
            ).json() == [1]
        async with factory() as session:
            assert (await session.scalars(datasets)).all() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_untrusted_role_membership(cluster):
    admin, url = cluster
    engine, factory = create_database(url, workspace_rls=True)
    with admin.begin() as conn:
        conn.exec_driver_sql("GRANT agenthub_control TO agenthub_workspace")
    try:
        async with factory() as session:
            with pytest.raises(RuntimeError, match="unprivileged"):
                await session.execute(ROWS)
    finally:
        with admin.begin() as conn:
            conn.exec_driver_sql("REVOKE agenthub_control FROM agenthub_workspace")
        await engine.dispose()


def test_all_workspace_columns_and_membership_bootstrap(cluster):
    from packages.core.workspace_rls import BOOTSTRAP_TABLES, PROTECTED_TABLES

    engine, _ = cluster
    with engine.connect() as conn:
        tables = set(
            conn.scalars(
                sa.text("""
            SELECT table_name FROM information_schema.columns
            WHERE table_schema='public' AND column_name='workspace_id'
        """)
            )
        )
        assert tables == {*PROTECTED_TABLES, *BOOTSTRAP_TABLES, "run_metrics_hourly"}
        conn.exec_driver_sql("SET LOCAL ROLE agenthub_workspace")
        for table in sorted(tables):
            assert conn.scalar(sa.text("SELECT row_security_active(:n)"), {"n": table}), table
        assert not conn.scalar(sa.text("SELECT count(*) FROM workspace_memberships"))
        conn.execute(sa.text("SELECT set_config('app.principal_id',:id,true)"), {"id": str(USER)})
        assert set(conn.scalars(sa.text("SELECT workspace_id FROM workspace_memberships"))) == {
            A,
            B,
        }
        conn.execute(sa.text("SELECT set_config('app.workspace_id',:id,true)"), {"id": str(A)})
        assert set(conn.scalars(sa.text("SELECT workspace_id FROM workspace_memberships"))) == {A}


def test_checkpoint_partition_follows_role_and_scope(cluster):
    import psycopg

    from scripts.bootstrap_checkpoint import bootstrap, checkpoint_dsn

    engine, url = cluster
    owner = url.replace("//agenthub_workspace:", "//postgres:")
    bootstrap(owner)
    bootstrap(owner)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "GRANT USAGE ON SCHEMA langgraph_checkpoint TO agenthub_workspace,agenthub_worker"
        )
        conn.exec_driver_sql(
            "GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA langgraph_checkpoint TO "
            "agenthub_workspace,agenthub_worker"
        )
        for wid in (A, B):
            conn.execute(
                sa.text("""
                INSERT INTO langgraph_checkpoint.checkpoints
                  (thread_id, checkpoint_ns, checkpoint_id, checkpoint)
                VALUES (:tid,'','one','{}'::jsonb)
            """),
                {"tid": f"agenthub:{wid}:{uuid4()}"},
            )
    for role, workspace, count in (
        ("workspace", None, 0),
        ("workspace", A, 1),
        ("worker", None, 2),
    ):
        from packages.agent_runtime.adapters.langgraph.checkpoint import (
            checkpoint_dsn as runtime_dsn,
        )

        target = url.replace("agenthub_workspace:", f"agenthub_{role}:")
        dsn = checkpoint_dsn(target)
        if workspace:
            with workspace_scope(verified(workspace)):
                dsn = runtime_dsn(target)
        with psycopg.connect(dsn) as db:
            if workspace:
                assert db.execute("SHOW app.workspace_id").fetchone()[0] == str(workspace)
            assert db.execute("SELECT count(*) FROM checkpoints").fetchone()[0] == count
            if role == "workspace":
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    db.execute(
                        "INSERT INTO checkpoints(thread_id,checkpoint_ns,checkpoint_id,checkpoint)"
                        " VALUES (%s,'','two','{}'::jsonb)",
                        (f"agenthub:{B}:{uuid4()}",),
                    )


def test_staged_switch(cluster):
    engine, _ = cluster
    with engine.connect() as conn:
        conn.exec_driver_sql("SET LOCAL search_path = public")
        set_enforcement(conn, enabled=False)
        active = sa.text("SELECT row_security_active('evaluation_datasets')")
        coach_active = sa.text("SELECT row_security_active('coach_bindings')")
        conn.exec_driver_sql("SET LOCAL ROLE agenthub_workspace")
        assert not conn.scalar(active)
        assert not conn.scalar(coach_active)
        assert not conn.scalar(
            sa.text("SELECT row_security_active('evaluation_run_blind_reviews')")
        )
        conn.exec_driver_sql("RESET ROLE")
        set_enforcement(conn, enabled=True)
        conn.exec_driver_sql("SET LOCAL ROLE agenthub_workspace")
        assert conn.scalar(active)
        assert conn.scalar(coach_active)
        assert conn.scalar(sa.text("SELECT row_security_active('evaluation_run_blind_reviews')"))
        assert not conn.scalar(sa.text("SELECT count(*) FROM evaluation_datasets"))


def production_settings(url, *, worker=False):
    from packages.core.config.settings import Settings

    return Settings(
        _env_file=None,
        testing=False,
        knowledge_warm_models_on_start=False,
        database_url=url,
        workspace_rls_enabled=True,
        process_role="worker" if worker else "api",
        rls_control_database_url=url.replace("agenthub_workspace:", "agenthub_control:")
        if worker
        else None,
        rls_worker_database_url=url.replace("agenthub_workspace:", "agenthub_worker:")
        if worker
        else None,
    )


@pytest.mark.asyncio
async def test_production_app(cluster):
    from apps.api.app import create_app

    admin, url = cluster
    app = create_app(production_settings(url))
    async with app.router.lifespan_context(app):
        assert auth.get_workspace_context in app.dependency_overrides
        app.dependency_overrides[api.get_current_principal] = lambda: PrincipalContext(
            request_id="test", trace_id="test", user_id=str(USER)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for wid, value in ((A, "1"), (B, "2")):
                response = await client.get(f"/api/v1/workspaces/{wid}/evaluation/datasets")
                assert response.status_code == 200, response.text
                assert [item["name"] for item in response.json()["items"]] == [value]
        factory = app.state.db_session_factory
        with workspace_scope(verified(A)):
            async with factory() as session:
                assert (await session.scalars(ROWS)).all() == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "table", ["approvals", "coach_bindings", "langgraph_checkpoint.checkpoint_writes"]
)
async def test_missing_enforcement_blocks_startup(cluster, table):
    from apps.api.app import create_app

    admin, url = cluster
    with admin.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    try:
        blocked = create_app(production_settings(url))
        with pytest.raises(RuntimeError, match="policies invalid"):
            async with blocked.router.lifespan_context(blocked):
                pytest.fail("RLS must be enforced before serving requests")
    finally:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["TO agenthub_worker", "USING (true)", "WITH CHECK (true)"])
async def test_restrictive_policy_must_cover_workspace_login(cluster, change):
    admin, url = cluster
    with admin.begin() as conn:
        conn.exec_driver_sql(f"ALTER POLICY ah_workspace ON approvals {change}")
    try:
        from apps.api.app import create_app

        app = create_app(production_settings(url))
        with pytest.raises(RuntimeError, match="policies invalid"):
            async with app.router.lifespan_context(app):
                pytest.fail("invalid restrictive guard accepted")
    finally:
        with admin.begin() as conn:
            conn.exec_driver_sql(
                f"ALTER POLICY ah_workspace ON approvals TO PUBLIC "
                f"USING ({migration.PREDICATE}) WITH CHECK ({migration.PREDICATE})"
            )


def test_configured_worker_tasks_use_verified_tenant(cluster, monkeypatch):
    from pydantic import SecretStr

    from apps.worker import runtime
    from apps.worker.tasks import approval_notifications, judge_calibration
    from packages.core.config import settings

    admin, url = cluster
    config = production_settings(url, worker=True).model_copy(
        update={
            "approval_webhook_enabled": True,
            "approval_webhook_workspace_id": A,
            "approval_webhook_url": SecretStr("https://hooks.example.org/approval"),
            "approval_webhook_secret": SecretStr("x" * 32),
        }
    )
    worker = runtime.WorkerRuntime()
    monkeypatch.setattr(runtime, "_WORKER_RUNTIME", worker)
    for module in (runtime, settings, approval_notifications):
        monkeypatch.setattr(module, "get_settings", lambda: config)
    seen = []

    async def inspect_factory(factory, payload, *, approval_evidence=None):
        if isinstance(payload, approval_notifications.ApprovalWebhook):
            assert isinstance(approval_evidence, approval_notifications.ApprovalEvidence)
        async with factory() as session:
            seen.append(
                (
                    await session.scalar(sa.text("SELECT current_user")),
                    (await session.scalars(ROWS)).all(),
                )
            )

    monkeypatch.setattr(approval_notifications, "deliver_notifications", inspect_factory)
    monkeypatch.setattr(judge_calibration, "recheck", inspect_factory)

    def binding(wid):
        return judge_calibration.DriftBinding(
            workspace_id=wid, run_id=uuid4(), actor_id=USER, report_hash="a" * 64, max_samples=2
        ).model_dump_json()

    with admin.begin() as conn:
        conn.exec_driver_sql("GRANT SELECT(id) ON workspaces TO agenthub_control")
    try:
        approval_notifications.notify_pending_approvals()
        monkeypatch.setenv(judge_calibration.ENV, f"[{binding(B)},{binding(B)}]")
        judge_calibration.monitor_judge_drift()
        assert seen == [
            ("agenthub_workspace", [1]),
            ("agenthub_workspace", [2]),
            ("agenthub_workspace", [2]),
        ]
        monkeypatch.setenv(judge_calibration.ENV, f"[{binding(A)},{binding(uuid4())}]")
        with pytest.raises(RuntimeError, match="ownership"):
            judge_calibration.monitor_judge_drift()
        assert len(seen) == 3
    finally:
        worker.shutdown()
        with admin.begin() as conn:
            conn.exec_driver_sql("REVOKE SELECT(id) ON workspaces FROM agenthub_control")


def test_drift_batch_is_scoped_once_per_binding_and_fenced_on_redelivery(cluster, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sqlalchemy.orm import Session

    from apps.worker import runtime
    from apps.worker.tasks import judge_calibration as drift
    from packages.evaluation.calibration.models import JudgeCalibrationRun, RubricVersion
    from packages.evaluation.calibration.reviews import METHOD
    from packages.model_gateway.contracts import ModelResponse

    admin, url = cluster
    config = production_settings(url, worker=True)
    worker = runtime.WorkerRuntime()
    monkeypatch.setattr(runtime, "_WORKER_RUNTIME", worker)
    monkeypatch.setattr(runtime, "get_settings", lambda: config)
    batch = []
    with Session(admin) as session, session.begin():
        session.execute(sa.text("GRANT SELECT(id) ON workspaces TO agenthub_control"))
        session.execute(
            sa.text(
                "GRANT SELECT, UPDATE ON evaluation_judge_calibration_runs TO agenthub_workspace"
            )
        )
        for wid in (A, B, A):
            rubric = RubricVersion(
                workspace_id=wid, name=str(uuid4()), version="1", created_by=USER
            )
            session.add(rubric)
            session.flush()
            run = JudgeCalibrationRun(
                workspace_id=wid,
                rubric_version_id=rubric.id,
                method_version=METHOD,
                status="CALIBRATED",
                next_check_at=datetime.now(UTC) - timedelta(days=1),
                metrics={"accuracy": 1.0},
                judge_config={"model_profile_id": str(uuid4()), "execution_hash": "test"},
                review_set={
                    "rubric": {},
                    "samples": [{"key": k, "split": "HOLDOUT"} for k in ("a", "b")],
                    "gold": {"a": "PASS", "b": "REJECT"},
                },
            )
            session.add(run)
            session.flush()
            run.report_hash = drift.report_hash(run)
            batch.append(
                drift.DriftBinding(
                    workspace_id=wid,
                    run_id=run.id,
                    actor_id=USER,
                    report_hash=run.report_hash,
                    max_samples=2,
                )
            )

    plan = SimpleNamespace(primary=SimpleNamespace(provider="fake", model="fake"))
    calls = []
    visits = []
    original = drift.recheck

    async def inspect(factory, binding):
        async with factory() as session:
            assert await session.scalar(sa.text("SELECT current_user")) == "agenthub_workspace"
            assert (await session.scalars(ROWS)).all() == [1 if binding.workspace_id == A else 2]
        visits.append(binding.run_id)
        return await original(factory, binding)

    async def resolve(session, binding, config):
        assert await session.scalar(sa.text("SELECT current_setting('app.workspace_id')")) == str(
            binding.workspace_id
        )
        return binding.run_id, plan

    async def generate(self, run_id, plan, key):
        calls.append((run_id, key))
        return ModelResponse(
            provider="fake", model="fake", content="PASS" if key == "a" else "REJECT"
        )

    monkeypatch.setattr(drift, "recheck", inspect)
    monkeypatch.setattr(drift, "_resolve", resolve)
    monkeypatch.setattr(drift, "prediction_request", lambda p, c, r, sample: sample["key"])
    monkeypatch.setattr(drift.SessionScopedModelGenerator, "generate_resolved", generate)

    def configure(items):
        monkeypatch.setenv(drift.ENV, "[" + ",".join(b.model_dump_json() for b in items) + "]")

    try:
        configure([batch[0], batch[0]])
        with pytest.raises(AgentHubError):
            drift.monitor_judge_drift()
        configure([batch[0], batch[1].model_copy(update={"workspace_id": uuid4()})])
        with pytest.raises(RuntimeError, match="ownership"):
            drift.monitor_judge_drift()
        assert visits == calls == []
        configure([batch[0].model_copy(update={"workspace_id": B})])
        with pytest.raises(RuntimeError, match="require attention"):
            drift.monitor_judge_drift()
        assert not calls
        visits.clear()
        configure(batch)
        expected = [(b.run_id, key) for b in batch for key in ("a", "b")]
        drift.monitor_judge_drift()
        assert visits == [b.run_id for b in batch]
        assert calls == expected
        drift.monitor_judge_drift()
        assert visits == [b.run_id for b in batch] * 2
        assert calls == expected
    finally:
        worker.shutdown()
        with admin.begin() as conn:
            conn.exec_driver_sql("REVOKE SELECT(id) ON workspaces FROM agenthub_control")
            conn.exec_driver_sql(
                "REVOKE SELECT, UPDATE ON evaluation_judge_calibration_runs FROM agenthub_workspace"
            )


def test_production_worker(cluster, monkeypatch):
    from apps.worker import runtime
    from apps.worker.tasks import approvals, evaluation_scoring

    admin, url = cluster
    config = production_settings(url, worker=True)
    worker = runtime.WorkerRuntime()
    monkeypatch.setattr(runtime, "_WORKER_RUNTIME", worker)
    monkeypatch.setattr(runtime, "get_settings", lambda: config)
    monkeypatch.setattr(approvals, "get_settings", lambda: config)
    job = uuid4()
    with admin.begin() as conn:
        conn.exec_driver_sql(
            "GRANT SELECT(id, workspace_id) ON evaluation_scoring_runs TO agenthub_control"
        )
        conn.exec_driver_sql(
            "INSERT INTO evaluation_scoring_runs "
            "(id, workspace_id, source_experiment_run_id, revision, state, profile_hash, "
            "evidence_snapshot_hash, method_version, created_by) "
            f"VALUES ('{job}','{A}','{uuid4()}',1,'PENDING','','','test','{USER}')"
        )
    seen = []

    async def execute(session, workspace, run):
        seen.append(
            (
                await session.scalar(sa.text("SELECT current_user")),
                (await session.scalars(ROWS)).all(),
            )
        )

    async def reconcile(settings, session_factory):
        async with session_factory() as session:
            await execute(session, None, None)

    monkeypatch.setattr(evaluation_scoring, "execute", execute)
    monkeypatch.setattr(approvals, "_reconcile_approval_runs", reconcile)
    try:
        task = evaluation_scoring.execute_scoring_run
        worker.initialize(config)
        task(str(A), str(job))
        with pytest.raises(RuntimeError, match="ownership"):
            task(workspace_id=str(B), scoring_run_id=str(job))
        with pytest.raises(RuntimeError, match="ownership"):
            task(str(A), str(uuid4()))
        approvals.reconcile_approval_runs()
        task(workspace_id=str(A), scoring_run_id=str(job))
        with pytest.raises(RuntimeError, match="Celery task"):
            worker.run(lambda factory: reconcile(config, factory), settings=config)
        assert seen[0] == seen[2] == ("agenthub_workspace", [1])
        assert seen[1][0] == "agenthub_worker" and sorted(seen[1][1]) == [1, 2]
        assert len(seen) == 3
        with admin.begin() as conn:
            conn.exec_driver_sql(
                "REVOKE SELECT(id,workspace_id) ON evaluation_scoring_runs FROM agenthub_control"
            )
        with pytest.raises(sa.exc.DBAPIError) as denied:
            task(str(A), str(job))
        assert denied.value.orig.sqlstate == "42501"
        assert len(seen) == 3
    finally:
        worker.shutdown()


@pytest.mark.asyncio
async def test_hourly_update_guard_under_verified_workspace_login(cluster):
    from datetime import UTC, datetime, timedelta

    from packages.core.workspace_rls import enforce_database_role
    from packages.observability.metrics import refresh_run_metrics
    from tests.integration.test_plat07_hourly import _add_run, _seed

    admin, url = cluster
    owner, seed = create_database(url.replace("//agenthub_workspace:", "//postgres:"))
    tenant, factory = create_database(url, workspace_rls=True, pool_size=1, max_overflow=0)
    enforce_database_role(tenant, "agenthub_workspace")
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=2)
    workspaces = []
    count = sa.text("SELECT count(*) FROM run_metrics_hourly")
    try:
        async with seed() as session:
            for _ in range(2):
                base = await _seed(session, label=f"guard-{uuid4().hex}")
                await _add_run(session, base, status="SUCCEEDED", created_at=start)
                await session.commit()
                workspaces.append(base["workspace_id"])
        with admin.begin() as conn:
            conn.exec_driver_sql("GRANT SELECT, UPDATE ON agent_runs TO agenthub_workspace")
            # Aggregates must prove a thread is not a reserved Coach thread,
            # including after revocation. No grant on chat content is needed.
            for table in ("coach_bindings", "coach_requests"):
                conn.exec_driver_sql(
                    f"GRANT SELECT(thread_id, workspace_id) ON {table} TO agenthub_workspace"
                )
            conn.exec_driver_sql(
                "GRANT SELECT, INSERT, DELETE ON run_metrics_hourly TO agenthub_workspace"
            )
        for wid in workspaces:
            with workspace_scope(verified(wid)):
                async with factory.begin() as s:
                    assert await refresh_run_metrics(s, wid, start=start, end=end) == 2

        with workspace_scope(verified(workspaces[0])):
            async with factory.begin() as s:
                assert await s.scalar(count) == 2
                result = await s.execute(
                    sa.text("""
                    UPDATE agent_runs SET total_tokens=total_tokens,
                        failure_code=NULL, cost_is_estimate=true
                """)
                )
                assert result.rowcount == 1
                assert await s.scalar(count) == 2
                for change in (
                    "total_tokens=NULL",
                    "failure_code='MODEL_TIMEOUT'",
                    "status='FAILED'",
                    "completed_at=NULL",
                    "model_step_count=3",
                    "total_input_tokens=NULL",
                    "total_output_tokens=NULL",
                    "total_cached_tokens=NULL",
                    "total_cost_amount=NULL",
                    "cost_currency='EUR'",
                    "cost_is_estimate=false",
                ):
                    sp = await s.begin_nested()
                    await s.execute(sa.text(f"UPDATE agent_runs SET {change}"))
                    assert await s.scalar(count) == 1, change
                    await sp.rollback()
                    assert await s.scalar(count) == 2
                await s.execute(
                    sa.text("UPDATE agent_runs SET started_at=started_at+interval '1 hour'")
                )
                assert await s.scalar(count) == 0

        with workspace_scope(verified(workspaces[1])):
            async with factory() as s:
                assert await s.scalar(count) == 2
    finally:
        await owner.dispose()
        await tenant.dispose()
        with admin.begin() as conn:
            conn.exec_driver_sql("REVOKE SELECT, UPDATE ON agent_runs FROM agenthub_workspace")
            conn.exec_driver_sql(
                "REVOKE INSERT, DELETE ON run_metrics_hourly FROM agenthub_workspace"
            )
