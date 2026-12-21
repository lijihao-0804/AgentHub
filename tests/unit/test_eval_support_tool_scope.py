"""Dispatch-time checks for persisted support fixtures, without a database."""

from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from packages.evaluation.policy.policy import policy_version_hash
from packages.evaluation.tool_adapter import ToolPolicy, _support_scope_allows
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolRisk,
    ToolSourceKind,
)
from packages.tools.dispatch_policy import DispatchRequest

pytestmark = pytest.mark.asyncio


def _case(write=False):
    case, workspace, actor, run, customer = (uuid4() for _ in range(5))
    binding = NS(
        id=uuid4(),
        workspace_id=workspace,
        agent_run_id=run,
        principal_id=actor,
        experiment_run_id=uuid4(),
        case_result_id=case,
        environment_instance_id=case,
        policy_version_id=uuid4(),
        lease_fence=3,
        origin="EVALUATION",
    )
    tool = ToolDefinition(
        identity="create_ticket" if write else "query_customer",
        revision_id=uuid4(),
        spec_hash="hash",
        description="",
        input_schema={},
        effect=ToolEffect.WRITE if write else ToolEffect.READ,
        approval_policy=ToolApprovalPolicy.ALWAYS if write else ToolApprovalPolicy.NEVER,
        risk_level=ToolRisk.HIGH if write else ToolRisk.LOW,
        timeout_seconds=5,
    )
    ref = f"AE6B-{case.hex}"
    request = DispatchRequest(
        NS(workspace_id=str(workspace), user_id=str(actor), execution_origin="EVALUATION"),
        run,
        tool,
        {"customer_ref": ref},
        "action_runtime" if write else "tool_runtime",
        "execution",
        None,
    )
    session = NS(
        scalar=AsyncMock(return_value="SANDBOX"),
        execute=AsyncMock(return_value=Mock()),
        add=Mock(),
        flush=AsyncMock(),
    )
    session.execute.return_value.one_or_none.return_value = (customer, ref, customer, ref, True)
    return session, binding, request


@pytest.mark.parametrize("write", [False, True])
async def test_local_fixture_scope_rechecks_current_turn_and_claim(write):
    session, binding, request = _case(write)
    assert await _support_scope_allows(session, binding, request, binding.case_result_id)
    query = session.execute.await_args.args[0]
    sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "DISPATCH_INTENT" in sql and "clock_timestamp()" in sql
    assert str(binding.agent_run_id) in sql and str(binding.principal_id) in sql
    assert str(binding.workspace_id) in sql and str(binding.case_result_id) in sql
    assert ("CLAIMED" in sql and "APPROVED" in sql) is write
    if write:
        assert str(request.definition.revision_id) in sql and "tickets.idempotency_key" in sql
    session.execute.return_value.one_or_none.return_value = None
    assert not await _support_scope_allows(session, binding, request, binding.case_result_id)


@pytest.mark.parametrize("write", [False, True])
async def test_no_other_customer_or_non_fixture(write):
    session, binding, request = _case(write)
    row = session.execute.return_value.one_or_none
    for index, replacement in [(2, uuid4()), (3, "other"), (4, False), (4, None)]:
        changed = list(row.return_value)
        changed[index] = replacement
        row.side_effect = [tuple(changed)]
        assert not await _support_scope_allows(session, binding, request, binding.case_result_id)
    row.side_effect = None
    other = replace(request, arguments={"customer_ref": "other"})
    assert not await _support_scope_allows(session, binding, other, binding.case_result_id)


@pytest.mark.parametrize("write", [False, True])
async def test_same_name_mcp_and_out_of_scope_calls_never_reach_permit(write):
    session, binding, request = _case(write)
    tool = request.definition
    for changed in (
        replace(tool, source_kind=ToolSourceKind.MCP),
        replace(tool, mcp_connection_id=uuid4()),
        replace(tool, identity="cancel_ticket" if write else "search_knowledge"),
        replace(tool, effect=ToolEffect.READ if write else ToolEffect.WRITE),
        replace(
            tool, approval_policy=ToolApprovalPolicy.NEVER if write else ToolApprovalPolicy.ALWAYS
        ),
    ):
        assert not await _support_scope_allows(
            session, binding, replace(request, definition=changed), binding.case_result_id
        )
    session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "field",
    [
        "workspace_id",
        "agent_run_id",
        "principal_id",
        "case_result_id",
        "environment_instance_id",
        "lease_fence",
    ],
)
async def test_binding_mismatch_denied(field):
    session, binding, request = _case()
    case = binding.case_result_id
    setattr(binding, field, None if field == "lease_fence" else uuid4())
    if field == "environment_instance_id":
        session.scalar.side_effect = ["SANDBOX", case]
    assert not await _support_scope_allows(session, binding, request, case)


async def test_unrelated_manual_sandbox_keeps_existing_guard():
    session, binding, request = _case()
    binding.environment_instance_id = uuid4()
    session.scalar.side_effect = ["SANDBOX", None]
    assert await _support_scope_allows(session, binding, request, binding.case_result_id)
    session.execute.assert_not_awaited()


async def test_adapter_denies_alias_before_guard_or_permit_and_records_revision():
    session, binding, request = _case(write=True)
    alias = replace(request.definition, source_kind=ToolSourceKind.MCP)
    session.execute.return_value.all.return_value = [
        (
            binding.case_result_id,
            binding.experiment_run_id,
            binding.policy_version_id,
            binding.policy_version_id,
        )
    ]
    session.scalar.side_effect = [binding, "SANDBOX", None]
    result = await ToolPolicy().authorize(session, replace(request, definition=alias))
    assert result.disposition == "DENY"
    assert result.reason == "support_fixture_scope_invalid"
    session.add.assert_called_once()
    evidence = session.add.call_args.args[0]
    assert evidence.kind == "TOOL_DISPATCH"
    assert evidence.payload_safe_json["decision"] == "DENY"
    assert evidence.payload_safe_json["tool_revision_id"] == str(alias.revision_id)


async def test_read_only_write_still_denied_by_frozen_policy():
    session, binding, request = _case(write=True)
    binding.policy_hash = policy_version_hash({"mode": "READ_ONLY"})
    version = NS(
        mode="READ_ONLY",
        status="PUBLISHED",
        policy_hash=binding.policy_hash,
        tool_rules={},
        allowed_resource_scopes=[],
        allowed_connection_ids=[],
        effect_allowlist=[],
        network_policy_ref=None,
        environment_profile_ref=None,
        limits={},
    )
    session.execute.return_value.all.return_value = [
        (
            binding.case_result_id,
            binding.experiment_run_id,
            binding.policy_version_id,
            binding.policy_version_id,
        )
    ]
    session.scalar.side_effect = [binding, "READ_ONLY", binding, version, version, None, None]
    result = await ToolPolicy().authorize(session, request)
    assert result.disposition == "DENY"
    assert result.reason == "mode_read_only"
