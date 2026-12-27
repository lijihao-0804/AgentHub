"""Review 27 group 17: isolated approval, actor and lease regression checks."""

import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from apps.worker.tasks import evaluation as worker
from packages.agent_runtime import approval_wait
from packages.agent_runtime.models import AgentRun
from packages.approvals.models import Approval
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import DispatchFence, bind_dispatch_fence
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation import drivers
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.models import EvaluationExperimentCaseResult, EvaluationExperimentRun
from packages.evaluation.policy.models import EvaluationRunBinding
from tests.unit.test_arch_eval_composition import _build
from tests.unit.test_convergence_worker_access import seats as seats
from tests.unit.test_rt06_approvals import proposal

pytestmark = pytest.mark.asyncio


def actor():
    return WorkspaceExecutionContext(
        organization={
            "principal": {"request_id": "r", "trace_id": "t", "user_id": str(uuid4())},
            "org_role": "MEMBER",
            "organization_id": str(uuid4()),
        },
        workspace_id=str(uuid4()),
        permissions={"evaluation_run", "agent_run"},
        execution_origin="EVALUATION",
    )


@pytest.mark.parametrize("fault", ["disabled", "downgrade", "other", "expired", "valid"])
@pytest.mark.parametrize("kind", ["fixture", "judge"])
async def test_dispatch_uses_current_actor_and_lease(monkeypatch, fault, kind):
    ctx = actor()
    session = AsyncMock()
    session.add = Mock()
    run_id = uuid4()
    session.scalar.side_effect = [fault != "disabled", run_id]
    factory = Mock(return_value=nullcontext(session))
    router, settings = await _build(monkeypatch, factory)
    monkeypatch.setattr(settings, "evaluation_sandbox_workspace_ids", {UUID(ctx.workspace_id)})
    current = ctx.model_copy(update={"permissions": ctx.permissions | {"extra"}})
    if fault == "downgrade":
        current = current.model_copy(update={"permissions": {"agent_run"}})
    elif fault == "other":
        current = actor()
    access = AsyncMock(return_value=NS(context=current))
    monkeypatch.setattr(worker.TenantService, "get_workspace_access", access)
    gateway = Mock()
    transport = Mock(return_value=NS(complete=AsyncMock(return_value="done")))
    monkeypatch.setattr(worker, "_production_model_gateway", gateway)
    monkeypatch.setattr(worker, "ModelGatewayJudgeClient", transport)
    client = worker._SessionScopedJudgeClient(factory, settings, ctx, object(), run_id=run_id)
    fence = DispatchFence(AsyncMock(return_value=fault != "expired"), asyncio.Event(), None)
    with bind_dispatch_fence(fence):
        call = (
            client.complete(system_prompt="synthetic", user_prompt="answer")
            if kind == "judge"
            else router.scenario_driver.fixture_factory(ctx)
        )
        if fault == "valid":
            await call
        else:
            with pytest.raises(asyncio.CancelledError if fault == "expired" else AgentHubError):
                await call
    assert gateway.call_count == int(fault == "valid" and kind == "judge")
    assert session.commit.await_count == int(fault == "valid" and kind == "fixture")
    assert session.add.call_count == session.commit.await_count
    if gateway.called:
        assert transport.call_args.args[1].permissions == ctx.permissions
        with pytest.raises(AgentHubError):
            await client.complete(system_prompt="synthetic", user_prompt="stale")
        gateway.assert_called_once()


@pytest.mark.parametrize("outcome", ["retry", "lost", "absent", "exhausted"])
async def test_renewal_retries_only_transient_errors(monkeypatch, outcome):
    sessions = [AsyncMock(), AsyncMock()]
    factory = Mock(side_effect=[nullcontext(s) for s in sessions])
    runner = worker.WorkerExperimentRunner(factory)
    run_id = uuid4()
    for session in sessions:
        session.scalar.return_value = run_id if outcome != "absent" else None
    error = worker.PoolTimeout("pool busy")
    runner.heartbeat = AsyncMock(
        side_effect={
            "lost": [False],
            "absent": [],
            "retry": [error, True],
            "exhausted": [error, error],
        }[outcome]
    )
    pause = AsyncMock()
    monkeypatch.setattr(worker.asyncio, "sleep", pause)
    fence = dict(run_id=run_id, owner="owner", generation=7, lease_seconds=30)
    if outcome == "exhausted":
        execution = Mock()
        settings = NS(evaluation_runner_heartbeat_seconds=3, evaluation_runner_lease_seconds=30)
        result = await runner._heartbeat_loop(
            run_id=run_id, owner="owner", generation=7, settings=settings, execution_task=execution
        )
        assert result == "EVALUATION_LEASE_LOST"
        execution.cancel.assert_called_once()
    else:
        assert await runner._renew(**fence) == (outcome == "retry")
    assert factory.call_count == (2 if outcome in {"retry", "exhausted"} else 1)
    assert runner.heartbeat.await_count == (0 if outcome == "absent" else factory.call_count)
    for index, call in enumerate(runner.heartbeat.await_args_list):
        assert call.args[0] is sessions[index] and call.kwargs == fence


@pytest.mark.parametrize(
    "fault",
    ["actor", "no_grant", "decision", "quorum", "resume", "second_wait", "wrong_id", "interrupt"],
)
async def test_failed_approval_workflow_cleans_bound_run_once(monkeypatch, fault):
    ctx = actor()
    run = NS(
        id=uuid4(),
        created_by=UUID(ctx.user_id),
        workspace_id=UUID(ctx.workspace_id),
        execution_policy_version_id=uuid4(),
        lease_owner="owner",
        lease_generation=2,
    )
    variant = NS(
        id=uuid4(),
        agent_version_id=uuid4(),
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
    )
    item = NS(
        id=uuid4(),
        category="APPROVAL",
        input={"request": "synthetic"},
        expected={"decision": "DENIED"},
    )
    identity = CaseExecutionIdentity(
        run.workspace_id, run.id, uuid4(), variant.id, item.id, 1, "owner", 2
    )
    row = proposal()
    result = NS(run_id=row.run_id, status="WAITING_APPROVAL")
    session = AsyncMock()
    session.scalar.return_value = row
    runtime = NS(
        session_factory=lambda: nullcontext(session),
        prepare_run=AsyncMock(return_value=NS(id=row.run_id)),
        execute_prepared_run=AsyncMock(return_value=result),
        approval_service=NS(
            decide=AsyncMock(
                return_value=NS(
                    id=row.id,
                    run_id=row.run_id,
                    decision_status="PENDING" if fault == "quorum" else "DENIED",
                )
            )
        ),
        resume=AsyncMock(return_value=result),
    )
    data = ctx.model_dump()
    data["organization"]["principal"]["user_id"] = str(uuid4())
    data["permissions"] = {"approve_action"} if fault != "no_grant" else {"workspace_read"}
    operator = WorkspaceExecutionContext.model_validate(data)
    approver = AsyncMock(return_value=operator)
    if fault == "actor":
        approver.side_effect = RuntimeError("operator unavailable")
    elif fault == "decision":
        runtime.approval_service.decide.side_effect = RuntimeError("vote unavailable")
    elif fault == "resume":
        runtime.resume.side_effect = RuntimeError("lost result")
    elif fault == "wrong_id":
        runtime.execute_prepared_run.return_value = NS(run_id=uuid4(), status="WAITING_APPROVAL")
    elif fault == "interrupt":
        runtime.execute_prepared_run.side_effect = asyncio.CancelledError()
    cleanup = AsyncMock(return_value=True)
    monkeypatch.setattr(drivers, "retire_bound_wait", cleanup)
    monkeypatch.setattr("packages.evaluation.policy.binding.create_or_get_binding", AsyncMock())
    monkeypatch.setattr(
        "packages.evaluation.evidence.collector.record_environment_fact", AsyncMock()
    )
    driver = drivers.AgentRuntimeEvaluationDriver(
        runtime, AsyncMock(return_value=ctx), approval_context_factory=approver
    )
    prepared = await driver.prepare(run=run, variant=variant, item=item, case_identity=identity)
    with pytest.raises((RuntimeError, AgentHubError, asyncio.CancelledError)):
        await prepared.execute()
    with pytest.raises(RuntimeError, match="ALREADY_DISPATCHED"):
        await prepared.execute()
    runtime.execute_prepared_run.assert_awaited_once_with(ctx, run_id=row.run_id)
    cleanup.assert_awaited_once_with(
        session,
        run_id=run.id,
        owner="owner",
        generation=2,
        case_id=identity.case_id,
        agent_run_id=row.run_id,
    )
    assert runtime.resume.await_count == int(fault in {"resume", "second_wait"})
    if runtime.resume.await_count:
        runtime.resume.assert_awaited_once_with(ctx, run_id=row.run_id, approval_id=row.id)
    assert runtime.approval_service.decide.await_count == int(
        fault in {"decision", "quorum", "resume", "second_wait"}
    )


@pytest.fixture
def waiting():
    engine = create_engine("sqlite://")
    with Session(engine, autoflush=False) as db:
        sql = db.connection().exec_driver_sql
        for model in (
            EvaluationExperimentRun,
            EvaluationExperimentCaseResult,
            AgentRun,
            EvaluationRunBinding,
            Approval,
        ):
            columns = ", ".join(f'"{column.name}"' for column in model.__table__.columns)
            sql(f"CREATE TABLE {model.__tablename__} ({columns})")
        ids = {
            name: uuid4().hex
            for name in (
                "run",
                "case",
                "agent",
                "workspace",
                "policy",
                "binding",
                "user",
                "approval",
                "version",
            )
        }
        sql(
            "INSERT INTO evaluation_experiment_runs (id,workspace_id,created_by,status,"
            "lease_owner,lease_generation,lease_expires_at,execution_policy_version_id) "
            "VALUES (:run,:workspace,:user,'RUNNING','owner',2,:expires,:policy)",
            {**ids, "expires": (datetime.now(UTC) + timedelta(minutes=3)).isoformat()},
        )
        sql(
            "INSERT INTO evaluation_experiment_case_results (id,workspace_id,experiment_run_id,"
            "agent_run_id,status,lease_owner,lease_generation) "
            "VALUES (:case,:workspace,:run,:agent,'RUNNING','owner',2)",
            ids,
        )
        sql(
            "INSERT INTO agent_runs (id,workspace_id,created_by,status,is_evaluation,"
            "waiting_approval_id,agent_version_id) "
            "VALUES (:agent,:workspace,:user,'WAITING_APPROVAL',1,:approval,:version)",
            ids,
        )
        sql(
            "INSERT INTO evaluation_run_bindings (id,workspace_id,agent_run_id,experiment_run_id,"
            "case_result_id,principal_id,origin,policy_version_id,lease_fence) "
            "VALUES (:binding,:workspace,:agent,:run,:case,:user,'EVALUATION',:policy,2)",
            ids,
        )
        sql(
            "INSERT INTO approvals (id,workspace_id,run_id,requested_by,agent_version_id,"
            "decision_status,execution_status,execution_attempt_count) "
            "VALUES (:approval,:workspace,:agent,:user,:version,'PENDING','NOT_STARTED',0)",
            ids,
        )
        session = AsyncMock()
        session.scalar.side_effect = db.scalar
        session.scalars.side_effect = db.scalars
        session.execute.side_effect = db.execute
        yield db, session, NS(**{k: UUID(v) for k, v in ids.items()})
    engine.dispose()


@pytest.mark.parametrize(
    "fault",
    [
        "valid",
        "old",
        "expired",
        "stale",
        "wrong_case",
        "wrong_actor",
        "wrong_binding",
        "wrong_policy",
        "owner",
        "claimed",
        "unknown",
        "online",
        "active_agent",
        "duplicate",
        "lease_mismatch",
    ],
)
async def test_exact_approval_and_locked_retirement(waiting, monkeypatch, fault):
    db, session, ids = waiting
    sql = db.connection().exec_driver_sql
    if fault == "old":
        sql("UPDATE evaluation_experiment_case_results SET lease_generation=1, lease_owner='prior'")
        sql("UPDATE evaluation_run_bindings SET lease_fence=1")
    elif fault == "expired":
        sql("UPDATE evaluation_experiment_runs SET lease_expires_at='2000-01-01T00:00:00+00:00'")
    elif fault == "wrong_actor":
        sql("UPDATE agent_runs SET created_by=?", (uuid4().hex,))
    elif fault == "wrong_binding":
        sql("UPDATE evaluation_run_bindings SET principal_id=?", (uuid4().hex,))
    elif fault == "wrong_policy":
        sql("UPDATE evaluation_run_bindings SET policy_version_id=?", (uuid4().hex,))
    elif fault == "online":
        sql("UPDATE agent_runs SET is_evaluation=0")
    elif fault == "active_agent":
        sql("UPDATE agent_runs SET execution_owner='other'")
    elif fault == "lease_mismatch":
        sql("UPDATE evaluation_run_bindings SET lease_fence=1")
    elif fault == "duplicate":
        sql(
            "INSERT INTO approvals (id,workspace_id,run_id,requested_by,agent_version_id,"
            "decision_status,execution_status,execution_attempt_count) "
            "SELECT ?,workspace_id,run_id,requested_by,agent_version_id,decision_status,"
            "execution_status,execution_attempt_count FROM approvals",
            (uuid4().hex,),
        )
    elif fault in {"claimed", "unknown"}:
        sql(
            "UPDATE approvals SET decision_status='APPROVED',execution_status=?,"
            "execution_attempt_count=1",
            ("CLAIMED" if fault == "claimed" else "UNKNOWN_OUTCOME",),
        )
    agent, row = db.get(AgentRun, ids.agent), db.get(Approval, ids.approval)
    parent = db.get(EvaluationExperimentRun, ids.run)
    case = db.get(EvaluationExperimentCaseResult, ids.case)
    pointer = NS(case_id=ids.case, generation=2)
    eligible = db.scalar(drivers._pending_decision(parent, ids.agent, pointer))
    assert (eligible is not None) == (fault in {"valid", "stale", "expired", "owner", "wrong_case"})
    event = AsyncMock()
    monkeypatch.setattr(approval_wait, "append_run_terminal_event", event)
    original = drivers.cancel_locked_wait

    async def cancel_loaded(session, **kwargs):
        assert "subtask_checkpoints" not in inspect(kwargs["agent_run"]).unloaded
        return await original(session, **kwargs)

    monkeypatch.setattr(drivers, "cancel_locked_wait", cancel_loaded)
    done = await drivers.retire_bound_wait(
        session,
        run_id=ids.run,
        owner="other" if fault == "owner" else "owner",
        generation=1 if fault == "stale" else 2,
        case_id=uuid4() if fault == "wrong_case" else ids.case,
        agent_run_id=ids.agent,
        recovery=fault == "old",
    )
    assert done == (fault in {"valid", "old", "claimed", "unknown", "duplicate"})
    assert event.await_count == session.commit.await_count == int(done)
    if fault in {"claimed", "unknown"}:
        assert agent.status == "NEEDS_ATTENTION" and row.decision_status == "APPROVED"
        assert row.execution_status == ("CLAIMED" if fault == "claimed" else "UNKNOWN_OUTCOME")
    elif done:
        assert agent.status == "CANCELLED" and row.decision_status == "CANCELLED"
    else:
        assert agent.status == "WAITING_APPROVAL" and row.decision_status == "PENDING"
    assert case.status == ("FAILED" if fault == "old" else "RUNNING")


@pytest.mark.parametrize(
    "category,old,expected",
    [
        ("APPROVAL", True, 1),
        ("APPROVAL", False, 0),
        ("INTERACTIVE", True, 0),
        ("MULTI_STEP", True, 0),
    ],
)
async def test_worker_recovers_old_single_run_wait_without_reexecution(
    waiting, monkeypatch, category, old, expected
):
    db, session, ids = waiting
    sql = db.connection().exec_driver_sql
    item = uuid4().hex
    sql("CREATE TABLE evaluation_dataset_items (id,workspace_id,category)")
    sql("INSERT INTO evaluation_dataset_items VALUES (?,?,?)", (item, ids.workspace.hex, category))
    sql("UPDATE evaluation_experiment_case_results SET dataset_item_id=?", (item,))
    if old:
        sql("UPDATE evaluation_experiment_case_results SET lease_generation=1,lease_owner='old'")
        sql("UPDATE evaluation_run_bindings SET lease_fence=1")
    event = AsyncMock()
    original = AsyncMock()
    monkeypatch.setattr(approval_wait, "append_run_terminal_event", event)
    monkeypatch.setattr(worker.ExperimentRunner, "recover_inflight_cases", original)
    runtime = Mock()
    runner = worker.WorkerExperimentRunner(Mock(), driver=runtime)
    await runner.recover_inflight_cases(session, run_id=ids.run)
    original.assert_not_awaited()
    await runner.recover_inflight_cases(session, run_id=ids.run, owner="owner", generation=2)
    original.assert_awaited_once_with(session, run_id=ids.run, owner="owner", generation=2)
    assert event.await_count == session.commit.await_count == expected
    assert not runtime.mock_calls


async def test_revoked_organization_is_hidden_before_episode_allocation(seats):
    db, session, workspace, user = seats
    run = NS(
        id=uuid4(), created_by=user, workspace_id=workspace, lease_owner="a", lease_generation=1
    )
    db.exec_driver_sql("CREATE TABLE evaluation_experiment_runs (id,workspace_id,created_by)")
    db.exec_driver_sql(
        "INSERT INTO evaluation_experiment_runs VALUES (?,?,?)",
        (run.id.hex, workspace.hex, user.hex),
    )
    db.exec_driver_sql("DELETE FROM organization_memberships")
    with pytest.raises(AgentHubError) as denied:
        await worker.WorkerExperimentRunner._active_case(session, run, NS(workspace_id=workspace))
    assert (denied.value.status_code, denied.value.code) == (404, "RESOURCE_NOT_FOUND")
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("resume", [False, True])
async def test_legacy_interactive_turn_uses_real_executor_gate(monkeypatch, resume):
    # The queue fixture has no frozen policy. Preparation nevertheless marks
    # each Run as an evaluation. Exercise the actual runtime acquisition gate.
    ctx = actor().model_copy(update={"execution_origin": "API"})
    parent = NS(
        id=uuid4(),
        workspace_id=UUID(ctx.workspace_id),
        created_by=UUID(ctx.user_id),
        execution_policy_version_id=None,
        lease_owner="creator",
        lease_generation=3,
    )
    agent = AgentRun(
        id=uuid4(),
        workspace_id=parent.workspace_id,
        thread_id=uuid4(),
        is_evaluation=True,
        created_by=parent.created_by,
        status="WAITING_APPROVAL" if resume else "RUNNING",
        waiting_approval_id=uuid4() if resume else None,
    )
    session = AsyncMock()
    router, _ = await _build(monkeypatch, lambda: nullcontext(session))
    transport = router.interactive_driver.scenarios.runtime
    monkeypatch.setattr(
        worker.TenantService, "get_workspace_access", AsyncMock(return_value=NS(context=ctx))
    )

    async def dispatched(context, **kwargs):
        assert context.user_id == ctx.user_id and context.permissions == ctx.permissions
        assert agent.execution_owner and kwargs["run_id"] == agent.id
        agent.status = "SUCCEEDED"
        return "done"

    execute = AsyncMock(side_effect=dispatched)
    monkeypatch.setattr(
        transport, "_resume_owned" if resume else "_execute_prepared_run_owned", execute
    )

    async def call(context):
        if resume:
            return await transport.resume(
                context, run_id=agent.id, approval_id=agent.waiting_approval_id
            )
        return await transport.execute_prepared_run(context, run_id=agent.id)

    session.scalar.side_effect = [agent, None]
    with pytest.raises(AgentHubError) as denied:
        await call(ctx)
    assert denied.value.code == "EVALUATION_EXECUTOR_REQUIRED"
    execute.assert_not_awaited()
    fence = DispatchFence(AsyncMock(return_value=True), asyncio.Event(), None)
    with bind_dispatch_fence(fence):
        context = await router.interactive_driver.context_factory(parent)
        assert context.execution_origin == "EVALUATION"
        session.scalar.side_effect = [agent, None, None, agent]
        assert await call(context) == "done"
        fence.stopped.set()
        with pytest.raises(asyncio.CancelledError):
            await router.interactive_driver.context_factory(parent)
    assert agent.execution_owner is None
    execute.assert_awaited_once()
