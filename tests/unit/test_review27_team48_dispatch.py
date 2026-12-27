"""Run the claimed action and its following model turn with synthetic grants and I/O."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.approvals import compute_logical_action_id
from packages.control_plane.rbac import resolve_permissions
from packages.core.execution_context.dispatch import current_dispatch_fence
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from packages.tools.actions import ActionExecutionResult, ActionRuntime
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolRisk,
    ToolSourceKind,
)
from tests.unit.test_arch_approval_receipts import case as case
from tests.unit.test_coach_presentation_inference import _case

pytestmark = pytest.mark.asyncio


async def _after_write(
    case,
    *,
    lost=None,
    history=False,
    mixed=False,
    changed_scope=None,
    revoke_before_model=False,
    tool_name="create_ticket",
    remote=False,
    source="HUMAN",
    **changes,
):
    graph_case = _case("sync", "Done.")
    graph, state = graph_case.graph, graph_case.state
    run, row = case.run, case.row
    graph.run = run
    graph.execution_owner_token = run.execution_owner
    run.input_text = "question"
    run.is_evaluation = False
    run.thread_id = None
    run.effective_memory_snapshot = {}
    run.effective_thread_history_snapshot = None
    run.effective_knowledge_snapshots = []
    run.effective_wiki_publications = []
    run.physical_read_count = 0
    principal = PrincipalContext(user_id=str(run.created_by), request_id="r", trace_id="t")

    def actor(role, workspace_role):
        return WorkspaceExecutionContext(
            organization=OrganizationContext(
                principal=principal,
                organization_id=case.ctx.organization.organization_id,
                org_role=role,
            ),
            workspace_id=str(run.workspace_id),
            workspace_role=workspace_role,
            permissions=resolve_permissions(role, workspace_role),
        )

    initial = graph.context = actor("OWNER", None)
    live = actor("MEMBER", "DEVELOPER")
    if lost:
        live = live.model_copy(update={"permissions": live.permissions - {lost}})
    if mixed:
        live = live.model_copy(update={"permissions": live.permissions | {"new_grant"}})
    if changed_scope == "actor":
        other = principal.model_copy(update={"user_id": str(uuid4())})
        organization = live.organization.model_copy(update={"principal": other})
        live = live.model_copy(update={"organization": organization})
    elif changed_scope == "organization":
        organization = live.organization.model_copy(update={"organization_id": str(uuid4())})
        live = live.model_copy(update={"organization": organization})
    elif changed_scope == "workspace":
        live = live.model_copy(update={"workspace_id": str(uuid4())})
    elif changed_scope == "origin":
        live = live.model_copy(update={"execution_origin": "EVALUATION"})
    row.tool_identity = tool_name
    row.decision_source = source
    row.execution_status, row.execution_attempt_count, row.claimed_at = "NOT_STARTED", 0, None
    proposal_round = changes.get("model_round_count", 1)
    row.logical_action_id = row.idempotency_key = compute_logical_action_id(
        workspace_id=run.workspace_id,
        run_id=run.id,
        tool_revision_id=row.tool_revision_id,
        canonical_args_hash=row.canonical_args_hash,
        proposal_ordinal=proposal_round * 1000,
    )
    # Claim, graph and runtime preflights, then consumption with the new locked roles.
    roles = ["MEMBER", "DEVELOPER"] if source == "HUMAN" else ["OWNER"]
    check = [run, row, None]
    case.session.scalar.side_effect = [run, None, row, *check, *check, *check, *roles, run, row]
    service = graph.service
    service.approval_service = case.svc
    service._load_resume_approval = AsyncMock(return_value=row)
    service._authoritative_run_context = AsyncMock(
        side_effect=lambda *_: initial if row.dispatch_started_at is None else live
    )

    async def send(*args, **kwargs):
        if remote:
            assert await current_dispatch_fence().take()
        return ActionExecutionResult.succeeded({"reference": "ok"})

    execute = AsyncMock(side_effect=send)
    service.action_runtime = ActionRuntime(
        session_factory=case.svc.session_factory,
        registry=SimpleNamespace(resolve_for=lambda _: SimpleNamespace(execute=execute)),
    )
    tool = ToolDefinition(
        row.tool_identity,
        row.tool_revision_id,
        "spec",
        "Synthetic write",
        {"type": "object"},
        ToolEffect.WRITE,
        ToolRisk.HIGH,
        ToolApprovalPolicy.ALWAYS,
        10,
        source_kind=ToolSourceKind.MCP if remote else ToolSourceKind.BUILTIN,
    )
    call = {"name": tool.identity, "arguments": {}, "tool_call_id": "c", "proposal_ordinal": 0}
    del state["turn_transcript"]
    state["messages"].append(
        ModelMessage("assistant", "", tool_calls=(ModelToolCall(tool.identity, {}, "c"),))
    )
    if history:
        run.thread_id = row.id
        state["messages"][2:2] = [ModelMessage("user", "prior"), ModelMessage("assistant", "past")]
    if remote:
        state["messages"].insert(-1, ModelMessage("assistant", "Working."))
    state.update(
        model_round_count=1,
        tool_call_count=1,
        approval_batch_version=1,
        history_message_count=2 if history else 0,
        memory_message_count=0,
        tool_definitions={tool.identity: tool},
        proposed_tool_calls=[call],
        action_calls=[{"approval_id": str(row.id), "call": call}],
    )
    state.update(changes)
    state.update(await graph.action_execute(state))
    execute.assert_awaited_once()
    assert row.execution_status == "SUCCEEDED" and row.execution_attempt_count == 1
    assert row.dispatch_started_at is not None and row.executed_at is not None
    if revoke_before_model:
        assert graph.context == live
        service._authoritative_run_context = AsyncMock(return_value=actor("MEMBER", "VIEWER"))
    state.update(await graph.observation(state))
    result = await graph.model(state)
    return result, graph_case, live


@pytest.mark.parametrize(
    "name,remote,round_number",
    [("create_ticket", False, 1), ("save_note", False, 2), ("submit_order", True, 2)],
)
async def test_developer_finishes_human_approved_write_without_admin_rights(
    case, name, remote, round_number
):
    result, turn, live = await _after_write(
        case, tool_name=name, remote=remote, model_round_count=round_number
    )
    assert result.get("final_output") == "Done.", result.get("failure_code")
    assert len(turn.requests) == 1
    assert turn.graph.context == live


@pytest.mark.parametrize(
    "lost", ["agent_run", "workspace_read", "tool_run", "run_action", "knowledge_run", "agent_edit"]
)
async def test_required_permission_lost_after_write_blocks_model(case, lost):
    result, turn, _ = await _after_write(case, lost=lost)
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
    assert not turn.requests


async def test_revocation_after_receipt_refresh_still_blocks_dispatch(case):
    result, turn, _ = await _after_write(case, revoke_before_model=True)
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
    assert not turn.requests


@pytest.mark.parametrize("scope", ["actor", "workspace", "organization", "origin"])
async def test_write_receipt_cannot_change_scope(case, scope):
    result, turn, _ = await _after_write(case, changed_scope=scope)
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
    assert not turn.requests


@pytest.mark.parametrize(
    "context",
    [
        {"history": True},
        {"physical_read_count": 1},
        {"memory_ids": ("selected",)},
        {"turn_evidence_registry": {"evidence": {}}},
        {"legacy_history_run_ids": ("selected",)},
        {"summary_revision_binding": {"version": 1}},
        {"tool_observations": [{"status": "SUCCESS"}]},
        {"source": "DELEGATED"},
        {"mixed": True},
    ],
)
async def test_protected_context_keeps_original_permission_check(case, context):
    result, turn, _ = await _after_write(case, **context)
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
    assert not turn.requests
