"""Opt-in PostgreSQL checks using the isolated workspace RLS cluster only."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.api import knowledge_dependencies
from apps.api.app import create_app
from apps.worker import runtime
from apps.worker.tasks import run_metrics_hourly as hourly
from packages.artifacts.models import Artifact
from packages.artifacts.schemas import ANALYSIS_FINDING
from packages.control_plane.models import OrganizationMembership, WorkspaceMembership
from packages.core.config import settings
from packages.core.database import create_database
from packages.core.execution_context.models import PrincipalContext
from packages.core.workspace_rls import BOOTSTRAP_TABLES, PROTECTED_TABLES, set_enforcement
from packages.threads.models import AgentThread
from tests.integration.test_plat07_hourly import _add_run, _seed
from tests.integration.test_workspace_rls import USER, cluster, production_settings, pytestmark

__all__ = ["cluster", "pytestmark"]


@pytest.fixture(scope="module")
def pair(cluster):
    admin, url = cluster

    async def seed():
        owner, factory = create_database(url.replace("//agenthub_workspace:", "//postgres:"))
        rows = {}
        try:
            async with factory() as session:
                hour = await session.scalar(text("SELECT date_trunc('hour', now(), 'UTC')"))
                for status in ("SUCCEEDED", "FAILED"):
                    base = await _seed(session, label=uuid4().hex)
                    wid, org = base["workspace_id"], base["organization_id"]
                    session.add(
                        OrganizationMembership(organization_id=org, user_id=USER, role="MEMBER")
                    )
                    await session.flush()
                    session.add(
                        WorkspaceMembership(
                            organization_id=org, workspace_id=wid, user_id=USER, role="DEVELOPER"
                        )
                    )
                    thread = AgentThread(
                        workspace_id=wid,
                        agent_id=base["version"].agent_id,
                        title="Synthetic",
                        created_by=USER,
                    )
                    session.add(thread)
                    await session.flush()
                    marker = uuid4().hex
                    artifact = Artifact(
                        workspace_id=wid,
                        thread_id=thread.id,
                        created_by=USER,
                        type=ANALYSIS_FINDING,
                        title="Synthetic",
                        content={
                            "question": "Result?",
                            "conclusion": marker,
                            "evidence": [],
                            "queries": [],
                        },
                    )
                    session.add(artifact)
                    await _add_run(
                        session, base, status=status, created_at=hour - timedelta(hours=2)
                    )
                    await session.commit()
                    rows[wid] = (artifact.id, marker)
            return rows
        finally:
            await owner.dispose()

    rows = asyncio.run(seed())
    with admin.begin() as conn:
        conn.exec_driver_sql("GRANT SELECT ON artifacts, agent_runs TO agenthub_workspace")
        for table in ("coach_bindings", "coach_requests"):
            conn.exec_driver_sql(
                f"GRANT SELECT(thread_id, workspace_id) ON {table} TO agenthub_workspace"
            )
    return rows


@pytest.mark.asyncio
async def test_export_switch_downgrade_and_revoke(cluster, pair, monkeypatch):
    admin, url = cluster
    a, b = pair
    monkeypatch.delenv("AGENTHUB_COACH_TOKEN", raising=False)
    app = create_app(
        production_settings(url).model_copy(update={"db_pool_size": 1, "db_max_overflow": 0})
    )

    async def authenticate(request, session):
        return PrincipalContext(request_id="close31", trace_id="close31", user_id=str(USER))

    monkeypatch.setattr(knowledge_dependencies, "get_current_principal", authenticate)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):

        async def export(workspace, source, status, error=None):
            artifact, marker = pair[source]
            path = f"/api/v1/workspaces/{workspace}/artifacts/{artifact}/export"
            response = await client.get(path)
            assert response.status_code == status
            for _, token in pair.values():
                assert (token in response.text) == (status == 200 and token == marker)
            if status == 200:
                assert response.headers["cache-control"] == "private, no-store"
            else:
                assert response.json()["error"]["code"] == error
                assert "content-disposition" not in response.headers

        await export(a, a, 200)
        await export(b, a, 404, "ARTIFACT_NOT_FOUND")
        await export(b, b, 200)
        await export(a, b, 404, "ARTIFACT_NOT_FOUND")
        where = " WHERE workspace_id=:wid AND user_id=:uid"
        params = {"wid": a, "uid": USER}
        with admin.begin() as conn:
            assert (
                conn.execute(
                    text("UPDATE workspace_memberships SET role='VIEWER'" + where), params
                ).rowcount
                == 1
            )
        await export(a, a, 403, "FORBIDDEN")
        with admin.begin() as conn:
            assert (
                conn.execute(text("DELETE FROM workspace_memberships" + where), params).rowcount
                == 1
            )
        await export(a, a, 404, "RESOURCE_NOT_FOUND")
        await export(b, b, 200)


def test_registered_hourly_task_persists_only_selected_workspace(cluster, pair, monkeypatch):
    admin, url = cluster
    a, b = pair
    config = production_settings(url, worker=True).model_copy(
        update={
            "run_metrics_hourly_workspaces": (a, b),
            "run_metrics_hourly_batch_hours": 4,
            "db_pool_size": 1,
            "db_max_overflow": 0,
        }
    )
    worker = runtime.WorkerRuntime()
    monkeypatch.setattr(runtime, "_WORKER_RUNTIME", worker)
    for module in (runtime, settings, hourly):
        monkeypatch.setattr(module, "get_settings", lambda: config)
    refresh = hourly.refresh_workspace
    visits = []

    async def observed(factory, workspace, batch_hours):
        async with factory() as session:
            assert await session.scalar(text("SELECT current_user")) == "agenthub_workspace"
            assert (await session.scalars(text("SELECT workspace_id FROM agent_runs"))).all() == [
                workspace
            ]
        visits.append(workspace)
        return await refresh(factory, workspace, batch_hours)

    monkeypatch.setattr(hourly, "refresh_workspace", observed)

    def totals():
        with admin.connect() as conn:
            return {
                wid: (runs, ok, failed)
                for wid, runs, ok, failed in conn.execute(
                    text("""
                SELECT workspace_id, sum(runs), sum(succeeded), sum(failed)
                FROM run_metrics_hourly GROUP BY workspace_id
            """)
                )
            }

    with admin.begin() as conn:
        conn.exec_driver_sql("GRANT SELECT(id) ON workspaces TO agenthub_control")
        conn.exec_driver_sql(
            "GRANT SELECT, INSERT, DELETE ON run_metrics_hourly TO agenthub_workspace"
        )
    try:
        worker.initialize(config)
        task = hourly.refresh_run_metrics_hourly
        task(str(a))
        assert totals() == {a: (1, 1, 0)}
        task(workspace_id=str(b))
        assert totals() == {a: (1, 1, 0), b: (1, 0, 1)}
        task(str(a))
        assert visits == [a, b, a]
        assert totals() == {a: (1, 1, 0), b: (1, 0, 1)}
    finally:
        worker.shutdown()


def test_aborted_enforcement_switch_restores_public_guards(cluster):
    admin, _ = cluster
    guards = text("""
        SELECT relname, relrowsecurity, relforcerowsecurity
        FROM pg_class WHERE relnamespace='public'::regnamespace
    """)

    def check(conn, enabled):
        flags = {name: (active, forced) for name, active, forced in conn.execute(guards)}
        for name in (*PROTECTED_TABLES, *BOOTSTRAP_TABLES):
            assert flags[name] == (enabled, enabled), name

    with admin.connect() as conn:
        check(conn, True)
        set_enforcement(conn, enabled=False)
        check(conn, False)
        conn.rollback()
    with admin.connect() as conn:
        check(conn, True)
        conn.exec_driver_sql("SET LOCAL ROLE agenthub_workspace")
        assert conn.scalar(text("SELECT count(*) FROM evaluation_datasets")) == 0
