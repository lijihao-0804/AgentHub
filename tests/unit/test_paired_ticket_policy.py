"""Synthetic ApprovalService regressions. No database, credentials or network."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from apps.api.receipt_connectors import configure_receipt_connectors
from packages.approvals import service
from packages.approvals.contracts import ApprovalExecutionStatus
from packages.approvals.receipt_connector import WorkspaceReceiptConnector, ledger_evidence
from packages.control_plane.rbac import RECONCILE_ACTION, WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError

SUCCESS = ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
GRANTS = frozenset({WORKSPACE_READ, RECONCILE_ACTION})
REF = "T-" + "a" * 32
paired_only = pytest.mark.skipif(
    "paired_ticket_workspaces" not in Settings.model_fields,
    reason="Paired approval opt-in patch not installed",
)


class Ledger:
    def __init__(self):
        self.calls = []
        self.mode = "ok"

    async def query(self, **kwargs):
        raise AssertionError("No ordinary lookup fallback")

    async def query_ticket(self, **identity):
        self.calls.append(identity)
        if len(self.calls) == 1 and self.mode == "missing":
            return ledger_evidence(None, **identity)
        body = dict(identity, found=True, status="SUCCEEDED", receipt={"ticket_ref": REF})
        body["workspace_id"] = str(identity["workspace_id"])
        if len(self.calls) == 2:
            if self.mode == "scope":
                body["workspace_id"] = str(uuid4())
            if self.mode == "reference":
                body["receipt"]["ticket_ref"] = "T-" + "b" * 32
        evidence = ledger_evidence(body, strict_ticket=True, **identity)
        if len(self.calls) == 2 and self.mode == "source":
            return replace(evidence, source="local-mcp-demo")
        return evidence


class Case:
    def __init__(self, monkeypatch):
        self.ws, owner, version, run_id = uuid4(), uuid4(), uuid4(), uuid4()
        self.ctx = SimpleNamespace(
            workspace_id=str(self.ws),
            organization=SimpleNamespace(organization_id=str(uuid4())),
            user_id=str(uuid4()),  # A delegated reconciler, not the original requester.
            permissions=GRANTS,
            request_id="unit",
        )
        now = datetime.now(UTC)
        self.run = SimpleNamespace(
            id=run_id,
            workspace_id=self.ws,
            created_by=owner,
            agent_version_id=version,
            status="NEEDS_ATTENTION",
            failure_code=None,
            completed_at=None,
        )
        self.row = SimpleNamespace(
            id=uuid4(),
            workspace_id=self.ws,
            run_id=run_id,
            agent_version_id=version,
            requested_by=owner,
            tool_identity="create_ticket",
            tool_revision_id=None,
            decision_status="APPROVED",
            execution_status="UNKNOWN_OUTCOME",
            logical_action_id="ticket",
            idempotency_key="ticket",
            claimed_at=now,
            dispatch_started_at=now,
            execution_attempt_count=1,
            canonical_arguments={},
            canonical_args_hash=canonical_json_hash({}),
            failure_code="UNKNOWN_OUTCOME",
            executed_at=None,
            safe_result=None,
        )
        self.settings = SimpleNamespace(
            adaptive_ticket_workspaces={self.ws}, paired_ticket_workspaces={self.ws}
        )
        self.ledger = Ledger()
        self.connector = WorkspaceReceiptConnector({self.ws: self.ledger})
        self.locked = False
        self.final_grants = GRANTS
        self.on_final = lambda: None
        self.factory = MagicMock()
        self.session = self.factory.return_value.__aenter__.return_value
        self.session.commit = AsyncMock()
        self.session.refresh = AsyncMock()
        self.svc = service.ApprovalService(self.factory, settings=self.settings)

        async def scalar(stmt):
            entity = stmt.column_descriptions[0].get("entity")
            if entity is service.AgentRun:
                return self.run
            if entity is service.Approval:
                lock = stmt._for_update_arg
                if lock is not None and not lock.read:
                    self.locked = True
                    self.on_final()
                return self.row
            return now

        async def permissions(session, context):
            assert session is self.session and context is self.ctx
            return self.final_grants if self.locked else GRANTS

        self.session.scalar = scalar
        self.audit = MagicMock()
        self.close = AsyncMock(return_value=False)
        self.probe = AsyncMock(wraps=service.verify_ticket_adaptive)
        monkeypatch.setattr(service, "verify_ticket_adaptive", self.probe)
        monkeypatch.setattr(service, "locked_actor_permissions", permissions)
        monkeypatch.setattr(service, "_close_reconciled_run", self.close)
        monkeypatch.setattr(service, "append_audit", self.audit)

    async def reconcile(self, **kwargs):
        return await self.svc.reconcile(
            self.ctx, self.row.id, conclusion=SUCCESS, receipt_connector=self.connector, **kwargs
        )

    async def reject(self, code):
        with pytest.raises(AgentHubError) as error:
            await self.reconcile()
        assert error.value.code == code
        assert error.value.status_code == (403 if code == "FORBIDDEN" else 409)
        assert self.locked and len(self.ledger.calls) == 2
        assert self.row.execution_status == "UNKNOWN_OUTCOME" and self.row.safe_result is None
        assert self.run.status == "NEEDS_ATTENTION" and self.row.execution_attempt_count == 1
        self.session.commit.assert_not_awaited()
        self.close.assert_not_awaited()
        self.audit.assert_not_called()


@pytest.fixture
def case(monkeypatch):
    return Case(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["source", "scope", "reference"])
async def test_inconsistent_receipt_material_rejected(case, mode):
    case.ledger.mode = mode
    await case.reject("RECONCILE_RECEIPT_UNVERIFIED")


@pytest.mark.asyncio
async def test_final_reconcile_grant_removed(case):
    case.final_grants = frozenset({WORKSPACE_READ})
    await case.reject("FORBIDDEN")


@paired_only
@pytest.mark.asyncio
async def test_final_read_grant_removed(case):
    case.final_grants = frozenset({RECONCILE_ACTION})
    await case.reject("FORBIDDEN")


@paired_only
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["owner", "actor"])
async def test_user_binding_changed_at_commit(case, change):
    def change_user():
        if change == "owner":
            case.row.requested_by = case.run.created_by = uuid4()
        else:
            case.ctx.user_id = str(uuid4())

    case.on_final = change_user
    await case.reject("ACTION_CLAIM_CHANGED")


@paired_only
@pytest.mark.asyncio
async def test_rebound_owner_stops_read_before_second_get(case, monkeypatch):
    query = case.ledger.query_ticket

    async def rebound(**identity):
        result = await query(**identity)
        case.row.requested_by = case.run.created_by = uuid4()
        return result

    monkeypatch.setattr(case.ledger, "query_ticket", rebound)
    with pytest.raises(AgentHubError) as error:
        await case.svc.query_external_receipt(
            case.ctx, case.row.id, receipt_connector=case.connector
        )
    assert (error.value.code, error.value.status_code) == ("ACTION_CLAIM_CHANGED", 409)
    assert len(case.ledger.calls) == 1
    case.session.commit.assert_not_awaited()


@paired_only
@pytest.mark.asyncio
async def test_missing_prefix_rechecks_grant_after_both_successes(case):
    case.ledger.mode = "missing"
    await case.reconcile()
    assert len(case.ledger.calls) == 3
    assert all(identity == case.ledger.calls[0] for identity in case.ledger.calls)
    assert case.row.execution_status == SUCCESS and case.row.execution_attempt_count == 1
    case.session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_permission_denied_after_second_read(case, monkeypatch):
    async def revoke(session, context):
        return frozenset() if len(case.ledger.calls) == 2 else GRANTS

    monkeypatch.setattr(service, "locked_actor_permissions", revoke)
    with pytest.raises(AgentHubError) as error:
        await case.reconcile()
    assert (error.value.code, error.value.status_code) == ("FORBIDDEN", 403)
    assert len(case.ledger.calls) == 2 and not case.locked
    case.session.commit.assert_not_awaited()
    case.audit.assert_not_called()


@paired_only
@pytest.mark.asyncio
async def test_final_foreign_source_is_not_a_verified_ledger(case, monkeypatch):
    original = case.svc._external_evidence

    async def substitute(*args):
        return replace(await original(*args), source="local-mcp-demo")

    monkeypatch.setattr(case.svc, "_external_evidence", substitute)
    await case.reject("RECONCILE_RECEIPT_UNVERIFIED")


@pytest.mark.asyncio
async def test_adaptive_defaults_stay_unchanged(case):
    del case.settings.paired_ticket_workspaces
    evidence = await case.svc.query_external_receipt(
        case.ctx, case.row.id, receipt_connector=case.connector
    )
    assert evidence.verified_conclusion == SUCCESS
    assert not {"schedule", "max_reads", "timeout_ms"} & case.probe.await_args.kwargs.keys()
    case.session.commit.assert_not_awaited()


@paired_only
@pytest.mark.asyncio
async def test_paired_get_then_post_verifies_again_and_replay_does_not_write(case):
    evidence = await case.svc.query_external_receipt(
        case.ctx, case.row.id, receipt_connector=case.connector
    )
    assert evidence.verified_conclusion == SUCCESS
    case.session.commit.assert_not_awaited()
    await case.reconcile()
    assert case.row.execution_status == SUCCESS
    assert case.row.safe_result["reconciliation"]["reconciled_by"] == case.ctx.user_id
    assert case.row.safe_result["reconciliation"]["source"] == "https-ledger"
    case.run.status = "SUCCEEDED"
    await case.reconcile()
    assert case.probe.await_count == 2 and len(case.ledger.calls) == 4
    for call in case.probe.await_args_list:
        assert call.kwargs["schedule"] == "paired"
        assert call.kwargs["max_reads"] == 3 and call.kwargs["timeout_ms"] == 1000
    case.session.commit.assert_awaited_once()
    case.audit.assert_called_once()


@pytest.mark.asyncio
async def test_manual_is_separate(case):
    await case.reconcile(manual=True, note="Independent declaration")
    assert case.row.safe_result["reconciliation"]["evidence_kind"] == "MANUAL_DECLARATION"
    case.probe.assert_not_awaited()
    assert not case.ledger.calls


@paired_only
def test_paired_requires_adaptive_and_endpoint(case):
    app = SimpleNamespace(state=SimpleNamespace(settings=case.settings))
    case.settings.receipt_endpoints = {}
    with pytest.raises(ValueError):
        configure_receipt_connectors(app)
    case.settings.adaptive_ticket_workspaces = set()
    with pytest.raises(ValueError):
        configure_receipt_connectors(app)
