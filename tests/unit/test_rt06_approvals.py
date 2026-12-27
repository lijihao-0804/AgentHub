"""Synthetic RT-06 tests. No live sockets, broker, provider, or database."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql

from apps.api.routes import approvals as routes
from packages.approvals import Approval, ApprovalDecisionStatus, notifications, service
from packages.control_plane.rbac import APPROVE_ACTION
from packages.core.errors.exceptions import AgentHubError
from packages.mcp import client, security
from packages.tools.contracts import ToolRisk

YES = ApprovalDecisionStatus.APPROVED
NO = ApprovalDecisionStatus.DENIED


def settings():
    return SimpleNamespace(
        approval_webhook_enabled=True,
        approval_webhook_workspace_id=uuid4(),
        approval_webhook_url=SecretStr("https://example.test/hook"),
        approval_webhook_secret=SecretStr("synthetic-key-" * 3),
        approval_dual_high_risk=True,
        testing=False,
    )


def context(workspace, user=None):
    return SimpleNamespace(
        workspace_id=str(workspace),
        user_id=str(user or uuid4()),
        permissions=frozenset({APPROVE_ACTION, "workspace_read"}),
        organization=SimpleNamespace(organization_id=str(uuid4())),
        request_id="test",
        execution_origin="API",
    )


def session_factory():
    session = AsyncMock()
    session.add = Mock()
    session.expunge = Mock()
    session.__aenter__.return_value = session
    return Mock(return_value=session), session


def approval_evidence(origin="API"):
    scope = SimpleNamespace(origin=origin, record_decision=AsyncMock())
    return SimpleNamespace(resolve=AsyncMock(return_value=scope))


def leased_run(ctx):
    return SimpleNamespace(
        id=uuid4(),
        created_by=UUID(ctx.user_id),
        status="RUNNING",
        execution_owner=uuid4().hex,
        execution_lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )


def proposal():
    return Approval(
        id=uuid4(),
        workspace_id=uuid4(),
        run_id=uuid4(),
        requested_by=uuid4(),
        agent_version_id=uuid4(),
        tool_identity="synthetic",
        logical_action_id="a",
        canonical_arguments={"private": "sensitive"},
        canonical_args_hash="hash",
        decision_status="PENDING",
        execution_status="NOT_STARTED",
        execution_attempt_count=0,
        required_approvals=2,
        proposal_round=4,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("risk,required", [(ToolRisk.HIGH, 2), (ToolRisk.MEDIUM, 1)])
@pytest.mark.parametrize("bound", [True, False])
async def test_frozen_risk_and_evaluation_isolation(monkeypatch, risk, required, bound):
    config = settings()
    factory, session = session_factory()
    ctx = context(config.approval_webhook_workspace_id)
    run = leased_run(ctx)
    session.scalar.side_effect = [run, None, datetime.now(UTC), datetime.now(UTC)]
    evidence = approval_evidence("FROZEN" if bound else "API")
    frozen = SimpleNamespace(
        identity="synthetic", revision_id=uuid4(), risk_level=risk, input_schema={}
    )
    monkeypatch.setattr(service.PublishedToolResolver, "resolve", AsyncMock(return_value=frozen))
    row = await service.ApprovalService(
        factory, settings=config, approval_evidence=evidence
    ).create_or_get(
        ctx,
        run_id=run.id,
        owner=run.execution_owner,
        agent_version_id=uuid4(),
        tool_revision_id=frozen.revision_id,
        tool_identity=frozen.identity,
        arguments={},
        input_schema={},
        proposal_ordinal=4002,
    )
    evidence.resolve.assert_awaited_once_with(
        session, workspace_id=row.workspace_id, run_id=run.id, actor_id=run.created_by
    )
    assert row.required_approvals == required and row.proposal_round == 4
    assert row.notification_status == (None if bound else "QUEUED")
    assert row.decision_source is None


async def vote(rows, ctx, choice=YES, *, workspace_role="APPROVER"):
    factory, session = session_factory()
    run = SimpleNamespace(
        id=rows[0].run_id,
        created_by=rows[0].requested_by,
        waiting_approval_id=rows[0].id,
        status="WAITING_APPROVAL",
        resume_pending=False,
    )
    session.scalar.side_effect = [run, "MEMBER", workspace_role, datetime.now(UTC)]
    session.scalars.return_value = rows
    evidence = approval_evidence()
    result, active, status = await service.ApprovalService(
        factory, approval_evidence=evidence
    ).decide_batch(
        ctx,
        [row.id for row in rows],
        decision=choice,
    )
    evidence.resolve.assert_awaited_once_with(
        session, workspace_id=rows[0].workspace_id, run_id=run.id, actor_id=run.created_by
    )
    assert status == run.status
    assert run.resume_pending == (active is not None)
    assert result == rows
    session.commit.assert_awaited_once()
    return active, session.add.call_count


@pytest.mark.asyncio
async def test_two_distinct_votes_one_resume_and_no_execution():
    row = proposal()
    one, two = context(row.workspace_id), context(row.workspace_id)
    assert await vote([row], one) == (None, 1)
    assert row.decision_status == "PENDING" and row.decided_by is None
    assert await vote([row], one) == (None, 0)
    assert await vote([row], two) == (row.id, 1)
    assert row.decision_status == "APPROVED" and str(row.decided_by) == two.user_id
    assert str(row.first_approved_by) == one.user_id
    assert await vote([row], two) == (None, 0)
    assert row.execution_status == "NOT_STARTED" and row.execution_attempt_count == 0


@pytest.mark.asyncio
async def test_self_revocation_denial_and_expiry():
    row = proposal()
    with pytest.raises(AgentHubError, match="own action"):
        await vote([row], context(row.workspace_id, row.requested_by))
    ctx = context(row.workspace_id)
    with pytest.raises(AgentHubError, match="permission"):
        await vote([row], ctx, workspace_role="VIEWER")
    await vote([row], ctx)
    assert await vote([row], ctx, NO) == (row.id, 1)
    assert row.decision_status == "DENIED" and row.execution_status == "NOT_STARTED"
    row = proposal()
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    assert await vote([row], context(row.workspace_id)) == (row.id, 0)
    assert row.decision_status == "EXPIRED" and row.first_approved_by is None


@pytest.mark.asyncio
async def test_batch_validates_before_votes():
    a, b = proposal(), proposal()
    b.workspace_id, b.run_id, b.requested_by = a.workspace_id, a.run_id, a.requested_by
    ctx = context(a.workspace_id)
    with pytest.raises(AgentHubError, match="distinct"):
        await vote([a, a], ctx)
    b.proposal_round += 1
    with pytest.raises(AgentHubError, match="active round"):
        await vote([a, b], ctx)
    b.proposal_round = a.proposal_round
    b.expires_at = datetime.now(UTC) - timedelta(seconds=5)
    with pytest.raises(AgentHubError, match="expired"):
        await vote([a, b], ctx)
    assert a.first_approved_by is None and b.decision_status == "EXPIRED"
    b = proposal()
    b.workspace_id, b.run_id, b.requested_by = a.workspace_id, a.run_id, a.requested_by
    assert await vote([a, b], ctx) == (None, 2)
    assert await vote([a, b], context(a.workspace_id)) == (a.id, 2)
    assert a.execution_status == b.execution_status == "NOT_STARTED"


@pytest.mark.asyncio
async def test_first_vote_route_never_resumes(monkeypatch):
    row = proposal()
    row.first_approved_at = datetime.now(UTC)
    fake = AsyncMock()
    fake.decide_batch.return_value = ([row], None, "WAITING_APPROVAL")
    monkeypatch.setattr(routes, "_approval_service", lambda _: fake)
    monkeypatch.setattr(routes, "_agent_run_service", Mock(side_effect=AssertionError))
    response = await routes.approve_approval(
        row.workspace_id, row.id, None, context(row.workspace_id)
    )
    assert response.approval.first_approved_at == row.first_approved_at
    assert response.run_status == "WAITING_APPROVAL"


@pytest.mark.parametrize(
    "url", ["http://example.test", "https://a@b", "https://a/?secret", "https://a/#secret"]
)
def test_disabled_and_invalid_configuration(url):
    config = settings()
    config.approval_webhook_enabled = False
    assert notifications.ApprovalWebhook.from_settings(config) is None
    config.approval_webhook_enabled = True
    config.approval_webhook_url = SecretStr(url)
    with pytest.raises(ValueError, match="Invalid approval webhook"):
        notifications.ApprovalWebhook.from_settings(config)


@pytest.mark.asyncio
async def test_no_socket_on_mixed_dns(monkeypatch):
    hook = notifications.ApprovalWebhook.from_settings(settings())
    monkeypatch.setattr(
        security, "_default_resolver", AsyncMock(return_value=("8.8.8.8", "127.0.0.1"))
    )
    connect = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(client.httpcore2.AnyIOBackend, "connect_tcp", connect)
    with pytest.raises(client.McpRemoteError):
        await notifications._send(hook, b"{}", uuid4())
    connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_signed_minimal_event_no_redirect_and_claim_before_send(monkeypatch):
    config = settings()
    hook = notifications.ApprovalWebhook.from_settings(config)
    factory, session = session_factory()
    row = proposal()
    row.workspace_id = hook.workspace_id
    session.scalar.side_effect = [row, None]

    async def redirect(self, request):
        session.commit.assert_awaited_once()
        assert row.notification_status == "UNKNOWN_OUTCOME"
        assert request.headers["Idempotency-Key"] == str(row.id)
        stamp = request.headers["X-AgentHub-Timestamp"].encode()
        expected = hmac.new(hook.key, stamp + b"." + request.content, hashlib.sha256).hexdigest()
        assert request.headers["X-AgentHub-Signature"] == "sha256=" + expected
        assert set(json.loads(request.content)) == {
            "approval_id",
            "event",
            "workspace_id",
            "run_id",
            "required_approvals",
            "expires_at",
        }
        return httpx2.Response(307, headers={"Location": "https://127.0.0.1"})

    monkeypatch.setattr(client._PinnedAsyncHTTPTransport, "handle_async_request", redirect)
    await notifications.deliver_notifications(factory, hook, approval_evidence=approval_evidence())
    statement = session.execute.await_args.args[0]
    assert "REJECTED" in statement.compile().params.values()
    claim = session.scalar.await_args_list[0].args[0]
    sql = str(claim.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE OF approvals SKIP LOCKED" in sql
    assert "waiting_approval_id = approvals.id" in sql
    assert row.decision_status == "PENDING" and row.execution_status == "NOT_STARTED"


@pytest.mark.asyncio
async def test_timeout_never_requeues(monkeypatch):
    hook = notifications.ApprovalWebhook.from_settings(settings())
    factory, session = session_factory()
    row = proposal()
    session.scalar.side_effect = [row, None]
    send = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(notifications, "_send", send)
    await notifications.deliver_notifications(factory, hook, approval_evidence=approval_evidence())
    send.assert_awaited_once()
    session.execute.assert_not_awaited()
    assert row.notification_status == "UNKNOWN_OUTCOME"


@pytest.mark.asyncio
async def test_batch_route_resumes_only_current_checkpoint(monkeypatch):
    first, second = proposal(), proposal()
    second.run_id, second.workspace_id = first.run_id, first.workspace_id
    fake = AsyncMock()
    fake.decide_batch.return_value = ([second, first], first.id, "WAITING_APPROVAL")
    fake.list_for_run.return_value = [first, second]
    runtime = AsyncMock()
    runtime.resume.return_value = SimpleNamespace(status="RUNNING")
    monkeypatch.setattr(routes, "_approval_service", lambda _: fake)
    monkeypatch.setattr(routes, "_agent_run_service", lambda _: runtime)
    ctx = context(first.workspace_id)
    payload = routes.ApprovalBatchRequest(approval_ids=[second.id, first.id], decision="APPROVED")
    result = await routes.decide_approvals(first.workspace_id, payload, None, ctx)
    runtime.resume.assert_awaited_once_with(ctx, run_id=first.run_id, approval_id=first.id)
    assert [row.id for row in result.items] == payload.approval_ids


def test_migration_offline_postgres(monkeypatch):
    import importlib
    import io

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module("migrations.versions.0089_approval_quorum")
    assert migration.down_revision == "0088_judge_calibration"
    buf = io.StringIO()
    ctx = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buf}
    )
    monkeypatch.setattr(migration, "op", Operations(ctx))
    migration.upgrade()
    migration.downgrade()
    sql = buf.getvalue()
    assert "decided_by <> first_approved_by" in sql
    assert "first_approved_by <> requested_by" in sql
    assert "DROP COLUMN required_approvals" in sql
    assert "Resolve pending dual approvals" in sql


def test_disabled_worker_task_does_not_open_runtime(monkeypatch):
    from apps.worker.tasks import approval_notifications as task

    config = settings()
    config.testing = True
    monkeypatch.setattr(task, "get_settings", lambda: config)
    monkeypatch.setattr(task, "run_in_worker_runtime", Mock(side_effect=AssertionError))
    task.notify_pending_approvals.run()


@pytest.mark.asyncio
async def test_off_or_nonmatching_workspace_stays_local():
    config = settings()
    config.approval_dual_high_risk = False
    factory, session = session_factory()
    ctx = context(uuid4())
    run = leased_run(ctx)
    session.scalar.side_effect = [run, None, datetime.now(UTC)]
    row = await service.ApprovalService(
        factory, settings=config, approval_evidence=approval_evidence()
    ).create_or_get(
        ctx,
        run_id=run.id,
        owner=run.execution_owner,
        agent_version_id=uuid4(),
        tool_revision_id=uuid4(),
        tool_identity="synthetic",
        arguments={},
        input_schema={},
        proposal_ordinal=0,
    )
    assert row.required_approvals == 1
    assert row.notification_status is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, outcome", [(204, "SENT"), (503, "UNKNOWN_OUTCOME"), (408, "UNKNOWN_OUTCOME")]
)
async def test_one_shot_transport_outcomes(monkeypatch, status, outcome):
    hook = notifications.ApprovalWebhook.from_settings(settings())
    send = AsyncMock(return_value=httpx2.Response(status))
    monkeypatch.setattr(client._PinnedAsyncHTTPTransport, "handle_async_request", send)
    assert await notifications._send(hook, b"{}", uuid4()) == outcome
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_commit_failure_prevents_network_attempt(monkeypatch):
    factory, session = session_factory()
    session.scalar.return_value = proposal()
    session.commit.side_effect = RuntimeError("simulated claim failure")
    send = AsyncMock()
    monkeypatch.setattr(notifications, "_send", send)
    with pytest.raises(RuntimeError, match="claim failure"):
        await notifications.deliver_notifications(
            factory,
            notifications.ApprovalWebhook.from_settings(settings()),
            approval_evidence=approval_evidence(),
        )
    send.assert_not_awaited()


def test_short_key_cannot_enable_delivery():
    config = settings()
    config.approval_webhook_secret = SecretStr("short-key")
    with pytest.raises(ValueError, match="Invalid approval webhook"):
        notifications.ApprovalWebhook.from_settings(config)


def test_inbox_adds_voting_progress_without_changing_run_history():
    from apps.api.schemas.approvals import ApprovalInboxResponse, ApprovalResponse

    row = proposal()
    ctx = context(row.workspace_id)
    inbox = ApprovalInboxResponse.for_reader(row, ctx).model_dump()
    history = ApprovalResponse.for_reader(row, ctx).model_dump()
    assert inbox.keys() - history.keys() == {
        "proposal_round",
        "required_approvals",
        "first_approved_at",
    }
    assert inbox["proposal_round"] == 4 and inbox["required_approvals"] == 2
    assert "first_approved_by" not in inbox
