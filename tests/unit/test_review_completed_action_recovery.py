"""Exercise consumed interrupts using a real graph and an isolated in-memory saver."""

from contextlib import asynccontextmanager
from copy import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime import runtime_service
from packages.agent_runtime.adapters.langgraph import (
    LangGraphCheckpointAdapter,
    compile_agent_graph,
    resume_command,
)
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolApprovalPolicy, ToolDefinition, ToolEffect, ToolRisk
from tests.unit.test_rt06_approval_graph import Round

pytestmark = pytest.mark.asyncio


async def _consumed(monkeypatch):
    case = Round()
    run, graph, service = case.run, case.graph, case.service
    tool = ToolDefinition(
        "synthetic",
        uuid4(),
        "b" * 64,
        "",
        {"type": "object"},
        ToolEffect.WRITE,
        ToolRisk.HIGH,
        ToolApprovalPolicy.ALWAYS,
        10,
    )
    published = {
        "spec_schema_version": 1,
        "model": {
            "profile_id": str(uuid4()),
            "credential_ref": str(uuid4()),
            "provider": "fake",
            "model": "fake",
            "temperature": 0.1,
            "max_tokens": 256,
            "timeout_seconds": 5,
            "capabilities": {"tool_calling": True},
        },
        "prompt": {"system_prompt": "test"},
        "tools": [
            {
                "tool_revision_id": str(tool.revision_id),
                "tool_spec_hash": tool.spec_hash,
                "effect": "WRITE",
            }
        ],
    }
    run.resolved_spec_hash = canonical_json_hash(published)
    run.created_by = uuid4()
    run.thread_id = None
    run.effective_knowledge_snapshots = []
    run.effective_wiki_publications = []
    case.version = SimpleNamespace(
        id=run.agent_version_id,
        workspace_id=run.workspace_id,
        spec_schema_version=1,
        resolved_spec=published,
        resolved_spec_hash=run.resolved_spec_hash,
    )
    spec = parse_frozen_agent_spec(published, workspace_id=run.workspace_id)
    state = {
        **service._initial_state(run, run.agent_version_id),
        "spec": spec,
        "runtime": spec.runtime,
        "tool_definitions": {tool.identity: tool},
        "model_round_count": 1,
    }
    call = ModelToolCall(tool.identity, {"subject": "one"}, "call-1")
    proposal = await graph.tool_proposal(
        {**state, "model_response": SimpleNamespace(tool_calls=(call,))}
    )
    case.app = compile_agent_graph(
        AgentRunState,
        nodes={"policy": graph.policy, "action_execute": graph.action_execute},
        edges=[("__START__", "policy"), ("action_execute", "__END__")],
        conditional_edges={"policy": graph.after_policy},
        checkpointer=case.saver,
    )
    await case.app.ainvoke({**state, **proposal}, case.config, durability="sync")
    (action,) = case.rows.values()
    action.requested_by = run.created_by
    action.decision_status = "APPROVED"
    action.idempotency_key = action.logical_action_id
    run.waiting_approval_id = action.id
    command, config = await case.command()
    # Stop at the last durable boundary before the action node publishes its update.
    await case.app.ainvoke(
        resume_command(command), config, interrupt_before=["action_execute"], durability="sync"
    )
    case.head = await case.saver.aget_tuple(case.config)
    assert case.head.pending_writes == []
    assert "branch:to:action_execute" in case.head.checkpoint["channel_values"]
    now = datetime.now(UTC)
    action.claimed_at = action.dispatch_started_at = action.executed_at = now
    action.execution_status = "SUCCEEDED"
    action.execution_attempt_count = 1
    action.safe_result = {"ticket": "existing"}
    case.action = action
    run.status = "WAITING_APPROVAL"
    run.resume_pending = True
    run.execution_owner = "new-owner"
    run.execution_lease_expires_at = now + timedelta(minutes=1)

    @asynccontextmanager
    async def lease(*args, **kwargs):
        yield "new-owner"

    @asynccontextmanager
    async def saver():
        yield case.saver

    async def invoke(initial, *, checkpointer, config):
        assert initial is None and checkpointer is case.saver and config == case.head.config
        result = await case.app.ainvoke(initial, config, durability="sync")
        assert result["executed_observations"]["call-1"].data == action.safe_result
        return result

    monkeypatch.setattr(runtime_service, "run_execution_lease", lease)
    monkeypatch.setattr(runtime_service, "_AgentRunGraph", lambda *a, **kw: graph)
    graph.invoke = AsyncMock(side_effect=invoke)
    graph.pending_finish = None
    graph.model_round_count = 1
    graph.context.permissions = {"agent_run"}
    graph.context.request_id = "test"
    service.checkpoint_adapter = LangGraphCheckpointAdapter("unused")
    service.checkpoint_adapter.checkpointer = saver
    service.action_runtime = AsyncMock()
    service.event_reader = AsyncMock()
    service.event_reader.latest_sequence.return_value = 1
    service.event_wakeup = None
    service._authoritative_run_context = AsyncMock(return_value=graph.context)
    service._complete_run = AsyncMock(return_value="done")
    service._fail_resume_safely = AsyncMock()
    case.session.scalar.side_effect = [run, None, run]
    case.session.get.side_effect = [run, case.version]
    case.session.scalars.return_value = [action]
    return case


async def _resume(case):
    return await case.service.resume(
        case.graph.context, run_id=case.run.id, approval_id=case.action.id
    )


async def test_resume_consumed_interrupt_reuses_success(monkeypatch):
    case = await _consumed(monkeypatch)
    assert await _resume(case) == "done"
    case.graph.invoke.assert_awaited_once()
    case.service.approval_service.claim_execution.assert_not_awaited()
    case.service.action_runtime.execute.assert_not_awaited()
    assert case.service._complete_run.await_args.kwargs["status"] == "SUCCEEDED"


@pytest.mark.parametrize(
    "change",
    [
        "version",
        "tool",
        "history",
        "owner",
        "sibling",
        "receipt",
        "pending",
        "head",
        "arguments",
        "logical_action",
        "missing_result",
        "unknown",
        "unarmed",
    ],
)
async def test_resume_refuses_conflicting_evidence(monkeypatch, change):
    case = await _consumed(monkeypatch)
    if change == "version":
        case.version.resolved_spec["prompt"]["system_prompt"] = "changed"
    elif change == "tool":
        case.version.resolved_spec["tools"][0]["tool_spec_hash"] = "c" * 64
        case.version.resolved_spec_hash = case.run.resolved_spec_hash = canonical_json_hash(
            case.version.resolved_spec
        )
    elif change == "owner":
        # Replace the owner *after* the guarded transition. A prior takeover
        # is rejected before verify_completed_action reaches this read.
        replaced = copy(case.run)
        replaced.status = "RUNNING"
        replaced.execution_owner = "different"
        case.session.get.side_effect = [replaced, case.version]
    elif change == "unarmed":
        case.run.resume_pending = False
    elif change == "arguments":
        case.action.canonical_arguments = {"subject": "changed"}
    elif change == "logical_action":
        case.action.logical_action_id = case.action.idempotency_key = "a" * 64
    elif change == "missing_result":
        case.action.safe_result = None
    elif change == "unknown":
        case.action.execution_status = "UNKNOWN_OUTCOME"
    elif change == "sibling":
        case.session.scalars.return_value = [case.action, copy(case.action)]
    elif change == "receipt":
        changed = copy(case.action)
        changed.safe_result = {"ticket": "different"}
        case.session.scalars.return_value = [changed]
    else:
        latest = await case.saver.aget_tuple(case.config)
        if change == "pending":
            latest.pending_writes.append(("task", "__error__", "conflict"))
        elif change == "history":
            case.head.checkpoint["channel_values"]["runtime"]["summary_policy"] = {"enabled": True}
        else:
            latest.config["configurable"]["checkpoint_id"] = "different"
        monkeypatch.setattr(case.saver, "aget_tuple", AsyncMock(side_effect=[case.head, latest]))
    with pytest.raises(AgentHubError) as exc:
        await _resume(case)
    assert exc.value.code == (
        "AGENT_HISTORY_SNAPSHOT_INVALID" if change == "history" else "APPROVAL_CHECKPOINT_INVALID"
    )
    case.service._fail_resume_safely.assert_awaited_once()
    case.graph.invoke.assert_not_awaited()
    case.service.approval_service.claim_execution.assert_not_awaited()
    case.service.action_runtime.execute.assert_not_awaited()
