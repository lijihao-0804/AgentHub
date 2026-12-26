"""Offline worker authorization checks. Only synthetic, in-memory rows."""

from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from apps.worker.tasks import evaluation, evaluation_scoring, memories
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation.scoring import dispatch

pytestmark = pytest.mark.asyncio


@pytest.fixture
def seats():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as db:
            user, org, workspace = uuid4(), uuid4(), uuid4()
            for ddl in (
                "users (id TEXT, is_active INTEGER)",
                "workspaces (id TEXT, organization_id TEXT)",
                "organization_memberships (organization_id TEXT, user_id TEXT, role TEXT)",
                "workspace_memberships (organization_id TEXT, workspace_id TEXT, user_id TEXT, "
                "role TEXT)",
            ):
                db.exec_driver_sql("CREATE TABLE " + ddl)
            db.exec_driver_sql("INSERT INTO users VALUES (?, 1)", (user.hex,))
            db.exec_driver_sql("INSERT INTO workspaces VALUES (?, ?)", (workspace.hex, org.hex))
            db.exec_driver_sql(
                "INSERT INTO organization_memberships VALUES (?, ?, 'MEMBER')", (org.hex, user.hex)
            )
            db.exec_driver_sql(
                "INSERT INTO workspace_memberships VALUES (?, ?, ?, 'DEVELOPER')",
                (org.hex, workspace.hex, user.hex),
            )
            session = MagicMock(
                scalar=AsyncMock(wraps=db.scalar),
                execute=AsyncMock(wraps=db.execute),
                commit=AsyncMock(),
            )
            yield db, session, workspace, user
    finally:
        engine.dispose()


@pytest.mark.parametrize("fault", ["missing", "disabled", "viewer", "other", "valid", "handoff"])
async def test_rescore_delivery_rechecks_actor_under_lock(seats, monkeypatch, fault):
    db, session, workspace, user = seats
    row = NS(
        id=uuid4(),
        workspace_id=workspace,
        created_by=None if fault == "missing" else user,
        state="PENDING",
        metrics_snapshot={"dispatch_phase": "RUNNING"},
    )
    if fault == "disabled":
        db.exec_driver_sql("UPDATE users SET is_active=0")
    if fault == "viewer":
        db.exec_driver_sql("UPDATE workspace_memberships SET role='VIEWER'")
    if fault == "other":
        db.exec_driver_sql("UPDATE workspace_memberships SET workspace_id=?", (uuid4().hex,))
    if fault == "handoff":
        row.metrics_snapshot = {"dispatch_phase": "QUEUED"}
        session.commit.side_effect = lambda: db.exec_driver_sql("UPDATE users SET is_active=0")
    monkeypatch.setattr(dispatch, "get_run", AsyncMock(return_value=row))
    score = AsyncMock()
    monkeypatch.setattr(dispatch.ScoringRunService, "execute_rescore", score)
    await evaluation_scoring.execute(session, workspace, row.id)
    if fault == "valid":
        score.assert_awaited_once_with(workspace_id=workspace, scoring_run_id=row.id)
    else:
        score.assert_not_awaited()
        assert row.state == "FAILED"
        assert row.metrics_snapshot == {"error_code": "FORBIDDEN"}
        await evaluation_scoring.execute(session, workspace, row.id)
        score.assert_not_awaited()


@pytest.mark.parametrize("fault", ["missing", "disabled", "workspace", "actor", "valid"])
async def test_memory_context_requires_current_identity(seats, monkeypatch, fault):
    db, session, workspace, user = seats
    principal = PrincipalContext(
        request_id="test", trace_id="test", user_id=None if fault == "missing" else str(user)
    )
    context = NS(
        user_id=str(uuid4() if fault == "actor" else user),
        workspace_id=str(uuid4() if fault == "workspace" else workspace),
        permissions={"agent_run"},
    )
    access = AsyncMock(return_value=NS(context=context))
    monkeypatch.setattr(memories.TenantService, "get_workspace_access", access)
    if fault == "disabled":
        db.exec_driver_sql("UPDATE users SET is_active=0")
    actual = await memories._authorized_memory_context(
        session, principal=principal, workspace_id=workspace
    )
    assert actual is (context if fault == "valid" else None)


@pytest.mark.parametrize(
    "fault", ["missing", "disabled", "viewer", "other", "swapped", "expired", "owner", "valid"]
)
async def test_experiment_rechecks_case_before_next_dispatch(seats, fault):
    db, session, workspace, user = seats
    run = NS(
        id=uuid4(), created_by=user, workspace_id=workspace, lease_owner="a", lease_generation=1
    )
    case = NS(id=uuid4(), workspace_id=workspace)
    db.exec_driver_sql(
        "CREATE TABLE evaluation_experiment_runs (id TEXT, workspace_id TEXT, created_by TEXT, "
        "status TEXT, lease_owner TEXT, lease_generation INTEGER, lease_expires_at DATETIME)"
    )
    db.exec_driver_sql(
        "CREATE TABLE evaluation_experiment_case_results (id TEXT, workspace_id TEXT, "
        "experiment_run_id TEXT, status TEXT, lease_owner TEXT, lease_generation INTEGER)"
    )
    db.exec_driver_sql(
        "INSERT INTO evaluation_experiment_runs VALUES (?, ?, ?, 'RUNNING', 'a', 1, '2099-01-01')",
        (run.id.hex, workspace.hex, user.hex),
    )
    db.exec_driver_sql(
        "INSERT INTO evaluation_experiment_case_results VALUES (?, ?, ?, 'RUNNING', 'a', 1)",
        (case.id.hex, workspace.hex, run.id.hex),
    )
    check = evaluation.WorkerExperimentRunner._active_case
    assert await check(session, run, case) == case.id
    if fault == "missing":
        run.created_by = None
    elif fault == "disabled":
        db.exec_driver_sql("UPDATE users SET is_active=0")
    elif fault == "viewer":
        db.exec_driver_sql("UPDATE workspace_memberships SET role='VIEWER'")
    elif fault == "other":
        db.exec_driver_sql("UPDATE workspace_memberships SET workspace_id=?", (uuid4().hex,))
    elif fault == "swapped":
        db.exec_driver_sql("UPDATE evaluation_experiment_runs SET created_by=?", (uuid4().hex,))
    elif fault == "expired":
        db.exec_driver_sql("UPDATE evaluation_experiment_runs SET lease_expires_at='2000-01-01'")
    elif fault == "owner":
        db.exec_driver_sql("UPDATE organization_memberships SET role='OWNER'")
        db.exec_driver_sql("DELETE FROM workspace_memberships")
    if fault in {"owner", "valid"}:
        assert await check(session, run, case) == case.id
    elif fault == "expired":
        assert await check(session, run, case) is None
    else:
        with pytest.raises(AgentHubError) as error:
            await check(session, run, case)
        assert error.value.status_code == 403


@pytest.mark.parametrize("fault", ["missing", "disabled", "other", "downgrade", "valid"])
async def test_evaluation_approval_requires_distinct_active_operator(seats, monkeypatch, fault):
    db, session, workspace, user = seats
    db.exec_driver_sql("UPDATE organization_memberships SET role='OWNER'")
    if fault == "disabled":
        db.exec_driver_sql("UPDATE users SET is_active=0")
    run = NS(id=uuid4(), workspace_id=workspace, created_by=None if fault == "missing" else uuid4())
    ctx = NS(
        user_id=str(user),
        workspace_id=str(uuid4() if fault == "other" else workspace),
        permissions=set() if fault == "downgrade" else {"approve_action"},
    )
    access = AsyncMock(return_value=NS(context=ctx))
    monkeypatch.setattr(evaluation.TenantService, "get_workspace_access", access)

    provider = evaluation.EvaluationApprovalActorProvider(lambda: nullcontext(session))
    if fault == "valid":
        assert await provider.context_for(run) is ctx
    else:
        with pytest.raises(AgentHubError) as error:
            await provider.context_for(run)
        assert error.value.code == "EVALUATION_APPROVAL_ACTOR_UNAVAILABLE"
