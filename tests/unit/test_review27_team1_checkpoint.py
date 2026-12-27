"""Consumed mixed rounds in a real in-memory graph, without any tool transport."""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.adapters.langgraph import (
    PostgresCheckpointProbe,
    checkpoint_config,
    compile_agent_graph,
    resume_command,
)
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.approvals.completed_checkpoint import completed_action_matches, completed_anchor
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolRisk,
)
from tests.unit.test_rt06_approval_graph import Round

pytestmark = pytest.mark.asyncio


def _definition(name, effect, policy):
    return ToolDefinition(
        name,
        uuid4(),
        "hash",
        "",
        {"type": "object", "properties": {"n": {"type": "integer"}}},
        effect,
        ToolRisk.LOW,
        policy,
        5,
    )


async def _mixed(*, denial=False, partial=False):
    case = Round()
    run = case.run
    run.created_by = uuid4()
    run.status = "WAITING_APPROVAL"
    run.resume_pending = True
    tools = [
        _definition("auto", ToolEffect.READ, ToolApprovalPolicy.NEVER),
        _definition("write", ToolEffect.WRITE, ToolApprovalPolicy.ALWAYS),
        _definition("read", ToolEffect.READ, ToolApprovalPolicy.ALWAYS),
    ]
    previous = await case.create(
        case.graph.context,
        proposal_ordinal=1000,
        tool_revision_id=tools[1].revision_id,
        tool_identity="write",
        arguments={"n": -1},
    )
    _success(previous, run)
    state = {
        "run_id": str(run.id),
        "agent_version_id": str(run.agent_version_id),
        "model_round_count": 2,
        "tool_definitions": {t.identity: t for t in tools},
        "runtime": {"max_identical_calls": 5, "max_tool_calls": 5},
    }
    calls = [
        ModelToolCall(name, {"n": i}, f"call-{i}")
        for i, name in enumerate(("auto", "write", "read", "write"))
    ]
    proposal = await case.graph.tool_proposal(
        {**state, "model_response": SimpleNamespace(tool_calls=calls)}
    )
    case.app = compile_agent_graph(
        AgentRunState,
        nodes={"policy": case.graph.policy, "action_execute": case.graph.action_execute},
        edges=[("__START__", "policy"), ("action_execute", "__END__")],
        conditional_edges={"policy": case.graph.after_policy},
        checkpointer=case.saver,
    )
    await case.app.ainvoke({**state, **proposal}, case.config, durability="sync")
    _, first, read, last = case.rows.values()
    first.decision_status = "APPROVED"
    read.decision_status = "APPROVED"
    if partial:
        await case.resume()
    last.decision_status = "DENIED" if denial else "APPROVED"
    active = last if partial else first
    run.waiting_approval_id = active.id
    command, config = await case.command()
    await case.app.ainvoke(
        resume_command(command), config, interrupt_before=["action_execute"], durability="sync"
    )
    _success(first, run)
    _success(read, run)
    if denial:
        last.requested_by = run.created_by
        last.execution_attempt_count = 0
    else:
        _success(last, run)
    head = await case.saver.aget_tuple(case.config)
    return case, active, head


def _success(row, run):
    row.requested_by = run.created_by
    row.decision_status = "APPROVED"
    row.execution_status = "SUCCEEDED"
    row.safe_result = {"value": row.canonical_arguments["n"]}
    row.execution_attempt_count = 1
    row.claimed_at = row.executed_at = datetime.now(UTC)
    if row.tool_identity == "write":
        row.dispatch_started_at = row.claimed_at


@pytest.mark.parametrize("partial", [False, True])
async def test_consumed_round_is_anchored_and_only_reuses_receipts(partial):
    case, active, head = await _mixed(partial=partial)
    run = case.run
    rows = list(reversed(case.rows.values()))

    @asynccontextmanager
    async def saver():
        yield case.saver

    probe = PostgresCheckpointProbe(
        SimpleNamespace(checkpointer=saver, config_for_run=checkpoint_config)
    )
    assert await completed_anchor(probe, run, rows) == active.id
    assert completed_action_matches(run, active, head)
    run.status = "RUNNING"
    assert not completed_action_matches(run, active, head)
    assert completed_action_matches(run, active, head, approvals=rows)
    case.service.action_runtime = AsyncMock()
    case.graph.context.permissions = {"agent_run"}
    case.graph.context.request_id = "test"
    result = await case.app.ainvoke(None, head.config, durability="sync")
    assert set(result["executed_observations"]) == {"call-1", "call-2", "call-3"}
    case.service.approval_service.claim_execution.assert_not_awaited()
    case.service.action_runtime.execute.assert_not_awaited()


async def test_denial_requires_typed_policy_observation():
    case, active, head = await _mixed(partial=True, denial=True)
    rows = list(case.rows.values())
    pre = head.checkpoint["channel_values"]["pre_observations"]
    assert isinstance(pre["call-3"], ToolResult)
    assert completed_action_matches(case.run, active, head, approvals=rows)
    untyped = deepcopy(head)
    untyped.checkpoint["channel_values"]["pre_observations"]["call-3"] = {}
    assert not completed_action_matches(case.run, active, untyped, approvals=rows)
    active.decision_status = "EXPIRED"
    assert not completed_action_matches(case.run, active, head, approvals=rows)


async def test_partial_evidence_never_resumes_a_batch():
    case, active, head = await _mixed()
    rows = list(case.rows.values())
    run = case.run
    run.status = "RUNNING"

    def matches(checkpoint=head, approvals=rows):
        return completed_action_matches(run, active, checkpoint, approvals=approvals)

    assert matches()
    assert not matches(approvals=rows[:-1])
    assert not matches(approvals=[*rows, rows[-1]])
    for row in rows:
        status = row.execution_status
        for invalid in ("UNKNOWN_OUTCOME", "CLAIMED", "CONFIRMED_SUCCEEDED", "NOT_STARTED"):
            row.execution_status = invalid
            assert not matches()
        row.execution_status = status
    for mutation in (
        lambda s: s["action_calls"].reverse(),
        lambda s: s["action_calls"].pop(),
        lambda s: s["pending_tool_calls"].clear(),
        lambda s: s["proposed_tool_calls"][2].update(proposal_ordinal=0),
        lambda s: s["action_calls"][1].update(approval_id=str(rows[-1].id)),
        lambda s: s["proposed_tool_calls"][3]["arguments"].update(n=55),
        lambda s: s.update(effective_knowledge_snapshots=[{"changed": True}]),
    ):
        changed = deepcopy(head)
        mutation(changed.checkpoint["channel_values"])
        assert not matches(changed)
