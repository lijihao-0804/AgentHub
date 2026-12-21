"""Approval boundary checks with synthetic sessions only."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.approvals.contracts import ApprovalDecisionStatus
from packages.approvals.models import Approval
from packages.approvals.notifications import deliver_notifications
from packages.approvals.service import ApprovalService
from packages.control_plane.rbac import APPROVE_ACTION
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.policy.models import EvaluationExecutionPolicyVersion, EvaluationRunBinding
from packages.evaluation.policy.policy import policy_version_hash

pytestmark = pytest.mark.asyncio


@pytest.fixture
def case():
    workspace, actor, run_id = uuid4(), uuid4(), uuid4()
    ctx = WorkspaceExecutionContext.model_validate(
        {
            "workspace_id": str(workspace),
            "permissions": [APPROVE_ACTION],
            "organization": {
                "principal": {"request_id": "req", "trace_id": "trace", "user_id": str(actor)},
                "organization_id": str(uuid4()),
                "org_role": "OWNER",
            },
        }
    )
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.execute.return_value = Mock()
    session.execute.return_value.all.return_value = []
    version = EvaluationExecutionPolicyVersion(
        id=uuid4(),
        workspace_id=workspace,
        mode="READ_ONLY",
        status="PUBLISHED",
        policy_hash=policy_version_hash({"mode": "READ_ONLY"}),
    )
    binding = EvaluationRunBinding(
        workspace_id=workspace,
        agent_run_id=run_id,
        principal_id=actor,
        origin="EVALUATION",
        policy_version_id=version.id,
        policy_hash=version.policy_hash,
        experiment_run_id=uuid4(),
        case_result_id=uuid4(),
    )
    row = Approval(
        id=uuid4(),
        workspace_id=workspace,
        run_id=run_id,
        requested_by=actor,
        decision_status="PENDING",
        logical_action_id="logical",
        tool_identity="tool",
        notification_status="QUEUED",
    )
    run = SimpleNamespace(
        id=run_id, created_by=actor, status="WAITING_APPROVAL", waiting_approval_id=row.id
    )
    settings = SimpleNamespace(
        approval_webhook_enabled=True, approval_webhook_workspace_id=workspace, testing=False
    )
    return SimpleNamespace(
        ctx=ctx,
        session=session,
        factory=Mock(return_value=session),
        version=version,
        binding=binding,
        row=row,
        run=run,
        settings=settings,
        keys=dict(workspace_id=workspace, run_id=run_id, actor_id=actor),
    )


async def propose(case, port):
    case.run.status = "RUNNING"
    case.run.waiting_approval_id = None
    case.run.execution_owner = uuid4().hex
    case.run.execution_lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    return await ApprovalService(
        case.factory, settings=case.settings, approval_evidence=port
    ).create_or_get(
        case.ctx,
        run_id=case.run.id,
        owner=case.run.execution_owner,
        agent_version_id=uuid4(),
        tool_revision_id=uuid4(),
        tool_identity="tool",
        arguments={},
        input_schema={"type": "object"},
        proposal_ordinal=0,
    )


@pytest.mark.parametrize("operation", ["create", "decide", "notify"])
async def test_missing_adapter_denies_before_writes(case, operation):
    case.session.scalar.side_effect = [case.run, "OWNER"]
    case.session.scalars.return_value = [case.row]
    with pytest.raises(AgentHubError) as error:
        if operation == "create":
            await propose(case, None)
        elif operation == "decide":
            await ApprovalService(case.factory).decide(
                case.ctx, case.row.id, decision=ApprovalDecisionStatus.DENIED
            )
        else:
            await deliver_notifications(
                case.factory, SimpleNamespace(workspace_id=case.row.workspace_id)
            )
    assert error.value.code == "APPROVAL_EVIDENCE_UNAVAILABLE"
    case.session.commit.assert_not_awaited()
    case.session.add.assert_not_called()


@pytest.mark.parametrize("fault", ["workspace", "actor", "hash", "marker"])
async def test_invalid_binding_never_queues(case, fault):
    if fault == "actor":
        case.binding.principal_id = uuid4()
    if fault == "hash":
        case.version.policy_hash = "invalid"
    case.session.scalar.side_effect = [
        case.run,
        uuid4() if fault == "workspace" else None,
        None if fault == "marker" else case.binding,
        None if fault == "marker" else case.binding,
        case.version,
    ]
    with pytest.raises(AgentHubError) as error:
        await propose(case, ApprovalEvidence())
    assert error.value.code == (
        "EVALUATION_BINDING_MISSING" if fault == "marker" else "EVALUATION_BINDING_CORRUPT"
    )
    case.session.commit.assert_not_awaited()
    case.session.add.assert_not_called()


@pytest.mark.parametrize("origin", ["API", "LEGACY", "FROZEN"])
async def test_only_online_run_can_queue(case, origin):
    if origin == "LEGACY":
        case.session.execute.return_value.all.return_value = [(uuid4(), uuid4(), None, None)]
    lookups = {
        "FROZEN": [case.binding, case.binding, case.version],
        "LEGACY": [None, None],
        "API": [None, None, None],
    }[origin]
    case.session.scalar.side_effect = [case.run, None, *lookups, None, datetime.now(UTC)]
    row = await propose(case, ApprovalEvidence())
    assert row.notification_status == ("QUEUED" if origin == "API" else None)
    case.session.commit.assert_awaited_once()


async def test_late_binding_suppresses_already_queued_notification(case):
    case.session.scalar.side_effect = [case.row, None, case.binding, case.binding, case.version]
    await deliver_notifications(
        case.factory,
        SimpleNamespace(workspace_id=case.row.workspace_id),
        approval_evidence=ApprovalEvidence(),
    )
    assert case.row.notification_status is None
    case.session.commit.assert_awaited_once()


async def test_independent_approver_records_one_fact_in_decision_transaction(case):
    principal = case.ctx.organization.principal.model_copy(update={"user_id": str(uuid4())})
    ctx = case.ctx.model_copy(
        update={"organization": case.ctx.organization.model_copy(update={"principal": principal})}
    )
    case.session.scalar.side_effect = [
        case.run,
        "OWNER",
        None,
        case.binding,
        case.binding,
        case.version,
        datetime.now(UTC),
        None,
    ]
    case.session.scalars.return_value = [case.row]
    await ApprovalService(case.factory, approval_evidence=ApprovalEvidence()).decide(
        ctx, case.row.id, decision=ApprovalDecisionStatus.DENIED, reason="private reason"
    )
    (fact,) = [
        call.args[0]
        for call in case.session.add.call_args_list
        if isinstance(call.args[0], EvaluationEvidenceRecord)
    ]
    assert fact.dedup_key == f"APPROVAL_FACT:{case.row.id}"
    assert fact.case_result_id == case.binding.case_result_id
    assert fact.payload_safe_json["decision"] == "DENIED"
    assert "private reason" not in str(fact.payload_safe_json)
    case.session.commit.assert_awaited_once()


async def test_marked_context_cannot_fall_back_to_api(case):
    case.ctx = case.ctx.model_copy(update={"execution_origin": "EVALUATION"})
    case.session.scalar.side_effect = [case.run, None, None, None, None]
    with pytest.raises(AgentHubError) as error:
        await propose(case, ApprovalEvidence())
    assert error.value.code == "EVALUATION_BINDING_MISSING"
    case.session.commit.assert_not_awaited()


async def test_mismatched_requester_cannot_write_decision(case):
    case.row.requested_by = uuid4()
    case.session.scalar.side_effect = [case.run, "OWNER"]
    case.session.scalars.return_value = [case.row]
    with pytest.raises(AgentHubError) as error:
        await ApprovalService(case.factory, approval_evidence=ApprovalEvidence()).decide(
            case.ctx, case.row.id, decision=ApprovalDecisionStatus.APPROVED
        )
    assert error.value.code == "APPROVAL_RUN_MISMATCH"
    assert case.row.decision_status == "PENDING"
    case.session.commit.assert_not_awaited()
