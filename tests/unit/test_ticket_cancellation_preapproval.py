from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.support.ticket_cancellation import (
    VerifiedCancelledIntent,
    VerifiedReplacementAuthorization,
    resolve_create_authorization,
)
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolRisk,
    ToolSourceKind,
)


@pytest.mark.asyncio
async def test_cancelled_intent_blocks_create_ticket_before_approval():
    workspace_id, organization_id, run_id, thread_id = (str(uuid4()) for _ in range(4))
    thread = SimpleNamespace(id=thread_id)
    context = SimpleNamespace(
        workspace_id=workspace_id,
        organization=SimpleNamespace(organization_id=organization_id),
    )
    run = SimpleNamespace(id=run_id, thread_id=thread_id)

    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(scalar=AsyncMock(return_value=thread))

    approval_service = SimpleNamespace(create_or_get=AsyncMock())
    service = SimpleNamespace(
        session_factory=sessions,
        cancelled_intent_provider=lambda *_: VerifiedCancelledIntent(
            workspace_id, organization_id, run_id, None, thread_id,
            uuid4(), "T-CANCELLED", True,
        ),
        reply_scope_case_id=None,
        action_runtime=None,
        approval_service=approval_service,
        checkpoint_adapter=object(),
    )
    graph = _AgentRunGraph.__new__(_AgentRunGraph)
    graph.service, graph.context, graph.run = service, context, run
    graph._stop_if_requested = AsyncMock(return_value=None)
    graph.step = AsyncMock()
    definition = ToolDefinition(
        identity="create_ticket", revision_id=uuid4(), spec_hash="a" * 64,
        description="create", input_schema={"type": "object"},
        effect=ToolEffect.WRITE, risk_level=ToolRisk.HIGH,
        approval_policy=ToolApprovalPolicy.ALWAYS, timeout_seconds=5,
        source_kind=ToolSourceKind.BUILTIN,
    )
    call_id = "stable-call"
    state = {
        "tool_definitions": {"create_ticket": definition},
        "pending_tool_calls": [{
            "tool_call_id": call_id, "name": "create_ticket",
            "arguments": {"customer_ref": "customer", "subject": "a paraphrase"},
            "invalid_code": None,
        }],
        "model_round_count": 1,
    }

    result = await graph.policy(state)

    failure = result["pre_observations"][call_id]
    assert failure.error_code == "CANCELLED_INTENT_REUSE_REQUIRED"
    approval_service.create_or_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_replacement_requires_separate_exact_server_authorization():
    workspace_id, organization_id, run_id, thread_id = (str(uuid4()) for _ in range(4))
    context = SimpleNamespace(
        workspace_id=workspace_id,
        organization=SimpleNamespace(organization_id=organization_id),
    )
    run = SimpleNamespace(id=run_id, thread_id=thread_id)
    thread = SimpleNamespace(id=thread_id)
    authorization = VerifiedReplacementAuthorization(
        workspace_id, organization_id, run_id, None, thread_id, uuid4(),
        "cust-ref", "authorized replacement", True,
    )
    def provider(*_):
        return authorization
    args = {"customer_ref": "cust-ref", "subject": "authorized replacement"}
    assert await resolve_create_authorization(
        provider, context=context, run=run, thread=thread, case_id=None, arguments=args,
    ) is authorization
    with pytest.raises(ValueError, match="REPLACEMENT_AUTHORIZATION_MISMATCH"):
        await resolve_create_authorization(
            provider, context=context, run=run, thread=thread, case_id=None,
            arguments={"customer_ref": "cust-ref", "subject": "paraphrase"},
        )
