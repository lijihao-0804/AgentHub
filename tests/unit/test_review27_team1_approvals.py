"""Offline checks for reconciliation, tenant-scoped reads and receipt timestamps."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql

from apps.worker.tasks import agent_runs
from packages.agent_runtime.models import AgentRunEvent
from packages.approvals import notifications
from packages.approvals.claim_state import proves_no_dispatch
from packages.approvals.contracts import ApprovalExecutionStatus as Status
from packages.approvals.models import Approval
from packages.approvals.receipt_connector import HttpReceiptConnector
from packages.approvals.reconciliation import ApprovalReconciliationService, _reconcile_locked
from packages.approvals.service import ApprovalService
from packages.control_plane.rbac import DEVELOPER_PERMISSIONS, RUN_ACTION
from packages.core.errors.exceptions import AgentHubError
from packages.mcp import client
from tests.unit.test_arch_approval_receipts import case as case
from tests.unit.test_rt06_approvals import (
    YES,
    approval_evidence,
    context,
    proposal,
    session_factory,
    settings,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("owner_lost", [False, True])
async def test_confirmation_closes_incomplete_graph_once(case, owner_lost):
    run, row, session = case.run, case.row, case.session
    run.status, run.failure_code = "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED"
    run.execution_owner = run.execution_lease_expires_at = run.final_output = None
    run.model_step_count = run.tool_call_count = 1
    row.execution_status = "UNKNOWN_OUTCOME"
    row.dispatch_started_at = case.now
    row.executed_at = None if owner_lost else case.now
    session.scalar.side_effect = [run, row, "OWNER", case.now, None, None]
    session.scalars.return_value = [row]
    await case.svc.reconcile(
        case.ctx, row.id, conclusion=Status.CONFIRMED_SUCCEEDED, manual=True, note="verified"
    )
    if owner_lost:
        session.scalar.side_effect = [None, None, None]
        changed, _ = await _reconcile_locked(session, run, False, approvals=[row])
        assert changed
    assert row.execution_status == "CONFIRMED_SUCCEEDED" and row.execution_attempt_count == 1
    assert (run.status, run.failure_code) == ("FAILED", "ACTION_CONFIRMED_RUN_INCOMPLETE")
    assert run.final_output is None and not run.resume_pending
    session.scalar.side_effect = [run, row, "OWNER"]
    await case.svc.reconcile(
        case.ctx, row.id, conclusion=Status.CONFIRMED_SUCCEEDED, manual=True, note="same"
    )
    events = [
        entry.args[0]
        for entry in session.add.call_args_list
        if isinstance(entry.args[0], AgentRunEvent)
    ]
    assert len(events) == 1 and events[0].payload["failure_code"] == run.failure_code
    assert row.safe_result["reconciliation"]["note"] == "verified"


@pytest.mark.parametrize("blocker", ["budget", "child", "actor", "sibling"])
async def test_confirmation_does_not_override_other_attention(case, blocker):
    run, row = case.run, case.row
    run.status, run.failure_code = "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED"
    run.execution_owner = run.execution_lease_expires_at = run.final_output = None
    run.completed_at = case.now
    row.execution_status = "UNKNOWN_OUTCOME"
    row.dispatch_started_at = row.executed_at = case.now
    rows = [row]
    if blocker == "actor":
        run.failure_code = "RUN_ACTOR_ACCESS_REVOKED"
    if blocker == "child":
        run.subtask_checkpoints = {"results": {"child": {"trace": {"unknown": True}}}}
    if blocker == "sibling":
        rows.append(Approval(execution_status="UNKNOWN_OUTCOME", decision_status="APPROVED"))
    case.session.scalar.side_effect = [run, row, "OWNER", case.now, uuid4()]
    case.session.scalars.return_value = rows
    await case.svc.reconcile(
        case.ctx, row.id, conclusion=Status.CONFIRMED_SUCCEEDED, manual=True, note="verified"
    )
    assert run.status == "NEEDS_ATTENTION" and not run.resume_pending


async def test_production_queries_exclude_evaluations_before_limit():
    factory, session = session_factory()
    session.scalars.return_value = []
    dispatch = AsyncMock()
    svc = ApprovalReconciliationService(factory, checkpoint_probe=Mock(), resume_dispatch=dispatch)
    assert await svc.reconcile_candidates() == {"scanned": 0, "changed": 0, "errors": 0}
    queries = [c.args[0] for c in session.scalars.await_args_list]
    assert len(queries) == 3
    for statement in queries:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "agent_runs.is_evaluation IS false" in sql.split("LIMIT")[0]
    dispatch.assert_not_awaited()


@pytest.mark.parametrize("status", ["WAITING_APPROVAL", "RUNNING", "CANCEL_REQUESTED"])
async def test_queued_evaluation_is_ignored_on_delivery(monkeypatch, status):
    factory, session = session_factory()
    run = SimpleNamespace(is_evaluation=True, status=status, waiting_approval_id=uuid4())
    session.scalar.return_value = run
    build = Mock(side_effect=AssertionError)
    monkeypatch.setattr(agent_runs, "_build_service", build)
    if status == "WAITING_APPROVAL":
        await agent_runs._resume_agent_run(
            None, uuid4(), run.waiting_approval_id, session_factory=factory
        )
    else:
        await agent_runs._execute_agent_run(
            None, workspace_id=uuid4(), run_id=uuid4(), request_id="test", session_factory=factory
        )
    assert run.status == status
    session.commit.assert_not_awaited()
    build.assert_not_called()


async def test_inbox_count_and_rows_share_the_same_scope():
    factory, session = session_factory()
    workspace = uuid4()
    online, evaluation = uuid4(), uuid4()
    with create_engine("sqlite://").connect() as db:
        db.exec_driver_sql(
            "CREATE TABLE agent_runs (id TEXT, workspace_id TEXT, is_evaluation INTEGER)"
        )
        db.exec_driver_sql(
            "CREATE TABLE approvals (id TEXT, workspace_id TEXT, run_id TEXT, "
            "decision_status TEXT, created_at INTEGER)"
        )
        for i, key in enumerate((online, evaluation)):
            db.exec_driver_sql(
                "INSERT INTO agent_runs VALUES (?, ?, ?)", (key.hex, workspace.hex, i)
            )
            db.exec_driver_sql(
                "INSERT INTO approvals VALUES (?, ?, ?, 'PENDING', ?)",
                (key.hex, workspace.hex, key.hex, i),
            )
        session.scalar.side_effect = db.scalar
        session.scalars.side_effect = lambda query: db.scalars(query.with_only_columns(Approval.id))
        service = ApprovalService(factory)
        for tab in (None, "PENDING", "DECIDED"):
            expected = ([], 0) if tab == "DECIDED" else ([online], 1)
            assert await service.list_page(context(workspace), tab, 1, 0) == expected
        assert await service.list(context(workspace)) == [online]
    session.scalar.side_effect = [SimpleNamespace(is_evaluation=True)]
    with pytest.raises(AgentHubError) as error:
        await service.decide_batch(context(workspace), [evaluation], decision=YES)
    assert error.value.status_code == 404
    session.commit.assert_not_awaited()


async def test_retired_claim_uses_ordered_db_timestamps_even_when_worker_is_behind(case):
    run, row = case.run, case.row
    run.execution_owner = run.execution_lease_expires_at = None
    row.execution_status = "NOT_STARTED"
    row.execution_attempt_count = 0
    row.claimed_at = None
    row.decided_at = case.now + timedelta(minutes=5)
    stamp = row.decided_at + timedelta(seconds=1)
    case.session.execute.return_value.scalar_one.side_effect = [stamp, stamp + timedelta(seconds=1)]
    case.session.scalar.side_effect = [run, None, row, run, row]
    assert await case.svc.claim_execution(case.ctx, row.id) is row
    run.execution_owner, run.execution_lease_expires_at = "worker", case.now + timedelta(minutes=1)
    run.status = "CANCEL_REQUESTED"
    assert not await case.svc.authorize_dispatch(
        case.ctx, row, run_id=run.id, owner="worker", consume=False
    )
    assert row.claimed_at == stamp and proves_no_dispatch(row)
    assert all("clock_timestamp" in str(c.args[0]) for c in case.session.execute.await_args_list)
    row.executed_at = row.claimed_at - timedelta(seconds=1)
    assert not proves_no_dispatch(row)


async def test_human_vote_does_not_grant_missing_run_action(case):
    case.row.decision_source = "HUMAN"
    case.ctx.permissions = DEVELOPER_PERMISSIONS - {RUN_ACTION}
    case.session.scalar.side_effect = [case.run, case.row, None, "OWNER"]
    assert not await case.svc.authorize_dispatch(
        case.ctx, case.row, run_id=case.run.id, owner="worker", consume=True
    )
    assert case.row.dispatch_started_at is None and proves_no_dispatch(case.row)


@pytest.mark.parametrize("expire_active", [True, False])
async def test_batch_expiry_commits_only_expirations(expire_active):
    factory, session = session_factory()
    first, second = proposal(), proposal()
    second.run_id, second.workspace_id, second.requested_by = (
        first.run_id,
        first.workspace_id,
        first.requested_by,
    )
    expired, other = (first, second) if expire_active else (second, first)
    expired.expires_at = datetime.now(UTC)
    run = SimpleNamespace(
        id=first.run_id,
        waiting_approval_id=first.id,
        created_by=first.requested_by,
        status="WAITING_APPROVAL",
        resume_pending=False,
    )
    session.scalar.side_effect = [run, "OWNER", expired.expires_at]
    session.scalars.return_value = [first, second]
    with pytest.raises(AgentHubError) as error:
        await ApprovalService(factory, approval_evidence=approval_evidence()).decide_batch(
            context(first.workspace_id), [first.id, second.id], decision=YES
        )
    assert error.value.code == "APPROVAL_EXPIRED" and run.resume_pending is expire_active
    assert expired.decision_status == "EXPIRED" and expired.decided_at == expired.expires_at
    assert other.decision_status == "PENDING" and other.first_approved_by is None
    session.commit.assert_awaited_once()
    session.add.assert_not_called()


@pytest.mark.parametrize("missing", [None, "workspace_id", "logical_action_id", "idempotency_key"])
async def test_only_explicitly_bound_receipts_confirm(monkeypatch, missing):
    workspace = uuid4()
    body = dict(
        workspace_id=str(workspace),
        logical_action_id="logical",
        idempotency_key="key",
        status="SUCCEEDED",
        found=True,
        receipt={"state": "done"},
    )
    if missing:
        del body[missing]
    requests = []

    async def respond(self, request):
        requests.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "application/json"},
            stream=httpx2.ByteStream(json.dumps(body).encode()),
        )

    monkeypatch.setattr(client._PinnedAsyncHTTPTransport, "handle_async_request", respond)
    result = await HttpReceiptConnector("https://ledger.example/v1").query(
        workspace_id=workspace, logical_action_id="logical", idempotency_key="key"
    )
    assert len(requests) == 1 and requests[0].method == "GET"
    assert requests[0].headers["X-AgentHub-Workspace-Id"] == str(workspace)
    assert (result.verified_conclusion == Status.CONFIRMED_SUCCEEDED) is (missing is None)
    assert result.authoritative is (missing is None)


async def test_workspace_hooks_have_distinct_destinations_and_bounded_batches(monkeypatch):
    config, second = settings(), uuid4()
    config.approval_webhook_batch_size = 12
    config.approval_webhooks = {
        second: {"url": SecretStr("https://another.example/hook"), "secret": SecretStr("y" * 32)}
    }
    hooks = notifications.ApprovalWebhook.from_settings(config)
    assert len(hooks) == 2 and hooks[0].key != hooks[1].key
    received = []

    async def claim(factory, workspace, evidence):
        return uuid4(), workspace.bytes

    async def send(hook, body, event_id):
        assert body == hook.workspace_id.bytes
        received.append((hook.workspace_id, event_id))
        return "UNKNOWN_OUTCOME"

    monkeypatch.setattr(notifications, "_claim", claim)
    monkeypatch.setattr(notifications, "_send", send)
    await notifications.deliver_notifications(None, hooks, approval_evidence=approval_evidence())
    assert len(set(received)) == 24
    for workspace in (config.approval_webhook_workspace_id, second):
        assert sum(w == workspace for w, _ in received) == 12
    config.approval_webhooks[config.approval_webhook_workspace_id] = config.approval_webhooks[
        second
    ]
    with pytest.raises(ValueError, match="Duplicate"):
        notifications.ApprovalWebhook.from_settings(config)
