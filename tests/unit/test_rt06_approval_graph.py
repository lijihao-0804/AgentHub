"""Real LangGraph interrupts over in-memory checkpoints. No external execution."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from packages.agent_runtime.adapters.langgraph import (
    checkpoint_config,
    compile_agent_graph,
    interrupt_payloads,
    resume_command,
)
from packages.agent_runtime.adapters.langgraph.checkpoint import _CHECKPOINT_MSGPACK_ALLOWLIST
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.agent_runtime.runtime_service import AgentRunService
from packages.approvals import Approval, compute_logical_action_id
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolApprovalPolicy, ToolDefinition, ToolEffect, ToolRisk

pytestmark = pytest.mark.asyncio


class Round:
    def __init__(self):
        self.rows = {}
        self.run = SimpleNamespace(id=uuid4(), workspace_id=uuid4(), agent_version_id=uuid4())
        self.config = checkpoint_config(self.run.workspace_id, self.run.id)
        self.saver = InMemorySaver(
            serde=JsonPlusSerializer(allowed_msgpack_modules=_CHECKPOINT_MSGPACK_ALLOWLIST)
        )
        self.session = AsyncMock()
        self.session.__aenter__.return_value = self.session
        self.service = object.__new__(AgentRunService)
        self.service.session_factory = Mock(return_value=self.session)
        self.service.trace_sink = None
        self.service.approval_service = SimpleNamespace(
            create_or_get=self.create, claim_execution=AsyncMock(side_effect=AssertionError)
        )
        self.service.checkpoint_adapter = object()
        self.service._load_resume_approval = AsyncMock(
            side_effect=lambda ctx, run, key: self.rows[key]
        )
        self.graph = object.__new__(_AgentRunGraph)
        self.graph.context = SimpleNamespace(
            workspace_id=str(self.run.workspace_id), execution_origin="API"
        )
        self.graph.run = self.run
        self.graph.service = self.service
        self.graph._emit = AsyncMock()
        self.graph._stop_if_requested = AsyncMock(return_value=None)
        self.graph.step = AsyncMock()
        self.app = compile_agent_graph(
            AgentRunState,
            nodes={"policy": self.graph.policy},
            edges=[("__START__", "policy"), ("policy", "__END__")],
            conditional_edges={},
            checkpointer=self.saver,
        )

    async def create(self, ctx, **kwargs):
        index = kwargs["proposal_ordinal"]
        key = UUID(int=index)
        if key not in self.rows:
            args_hash = canonical_json_hash(kwargs["arguments"])
            logical_action_id = compute_logical_action_id(
                workspace_id=self.run.workspace_id,
                run_id=self.run.id,
                tool_revision_id=kwargs["tool_revision_id"],
                canonical_args_hash=args_hash,
                proposal_ordinal=index,
            )
            self.rows[key] = Approval(
                id=key,
                proposal_round=index // 1000,
                workspace_id=self.run.workspace_id,
                run_id=self.run.id,
                agent_version_id=self.run.agent_version_id,
                tool_revision_id=kwargs["tool_revision_id"],
                tool_identity=kwargs["tool_identity"],
                canonical_arguments=dict(kwargs["arguments"]),
                logical_action_id=logical_action_id,
                idempotency_key=logical_action_id,
                canonical_args_hash=args_hash,
                decision_status="PENDING",
                execution_status="NOT_STARTED",
            )
        return self.rows[key]

    async def start(self, legacy=False):
        tool = ToolDefinition(
            "synthetic",
            uuid4(),
            "spec",
            "",
            {"type": "object", "properties": {"secret": {"type": "string"}}},
            ToolEffect.WRITE,
            ToolRisk.HIGH,
            ToolApprovalPolicy.ALWAYS,
            10,
        )
        state = {
            "tool_definitions": {tool.identity: tool},
            "model_round_count": 3,
            "runtime": {"max_identical_calls": 5, "max_tool_calls": 5},
        }
        calls = [
            ModelToolCall(tool.identity, {"secret": f"private-{i}"}, f"provider-{i}")
            for i in range(3)
        ]
        proposal = await self.graph.tool_proposal(
            {**state, "model_response": SimpleNamespace(tool_calls=calls)}
        )
        if legacy:
            proposal.pop("approval_batch_version")
        return await self.app.ainvoke({**state, **proposal}, self.config)

    async def command(self):
        checkpoint = await self.saver.aget_tuple(self.config)
        pending = self.service._pending_approval_interrupts(checkpoint)
        (payload,) = interrupt_payloads({"__interrupt__": pending})
        active = self.rows[UUID(payload["approval_id"])]
        self.session.scalars.return_value = [
            self.rows[UUID(item["approval_id"])] for item in payload.get("approval_batch", [])
        ]
        cmd = await self.service._approval_resume_payload(self.run, active, checkpoint)
        return cmd, checkpoint.config

    async def resume(self):
        cmd, config = await self.command()
        return await self.app.ainvoke(resume_command(cmd), config)


async def test_one_interrupt_for_same_round_and_independent_results():
    case = Round()
    interrupted = await case.start()
    (payload,) = interrupt_payloads(interrupted)
    assert len(case.rows) == len(payload["approval_batch"]) == 3
    assert "private-" not in str(payload) and "provider-" not in str(payload)
    a, b, c = case.rows.values()
    a.decision_status = c.decision_status = "APPROVED"
    b.decision_status = "DENIED"
    done = await case.resume()
    assert not interrupt_payloads(done)
    assert [item["approval_id"] for item in done["action_calls"]] == [str(a.id), str(c.id)]
    assert done["pre_observations"]["provider-1"].error_code == "TOOL_APPROVAL_DENIED"
    assert all(row.execution_status == "NOT_STARTED" for row in case.rows.values())
    case.service.approval_service.claim_execution.assert_not_awaited()


async def test_partial_resume_replays_snapshot_and_waits_for_pending_quorum():
    case = Round()
    await case.start()
    a, b, c = case.rows.values()
    a.decision_status = "APPROVED"
    b.required_approvals = 2
    b.first_approved_by = uuid4()
    c.decision_status = "EXPIRED"
    wait = await case.resume()
    (payload,) = interrupt_payloads(wait)
    assert payload["approval_id"] == str(b.id)
    assert len(payload["approval_batch"]) == 1
    assert not wait.get("action_calls")
    with pytest.raises(AgentHubError, match="bindings"):
        await case.command()
    b.decision_status = "APPROVED"
    done = await case.resume()
    assert not interrupt_payloads(done)
    assert [item["approval_id"] for item in done["action_calls"]] == [str(a.id), str(b.id)]
    assert done["pre_observations"]["provider-2"].approval_decision == "EXPIRED"


async def test_old_serial_checkpoint_still_creates_one_proposal_per_interrupt():
    case = Round()
    wait = await case.start(legacy=True)
    for count in range(1, 4):
        (payload,) = interrupt_payloads(wait)
        assert "approval_batch" not in payload and len(case.rows) == count
        case.rows[UUID(payload["approval_id"])].decision_status = "DENIED"
        wait = await case.resume()
    assert not interrupt_payloads(wait)
    assert not wait["action_calls"] and len(wait["pre_observations"]) == 3


@pytest.mark.parametrize("tamper", ["pending", "order", "arguments", "revision"])
async def test_corrupt_or_premature_resume_cannot_schedule_an_action(tamper):
    case = Round()
    await case.start()
    for row in case.rows.values():
        row.decision_status = "APPROVED"
    cmd, config = await case.command()
    last = list(case.rows.values())[-1]
    if tamper == "pending":
        last.decision_status = "PENDING"
    elif tamper == "order":
        cmd["approval_batch"].reverse()
    elif tamper == "arguments":
        last.canonical_args_hash = "wrong"
    else:
        last.tool_revision_id = uuid4()
    with pytest.raises(AgentHubError) as exc:
        await case.app.ainvoke(resume_command(cmd), config)
    assert exc.value.code == "APPROVAL_RESUME_MISMATCH"
    case.service.approval_service.claim_execution.assert_not_awaited()


async def test_pending_quorum_never_consumes_checkpoint(monkeypatch):
    case = Round()
    await case.start()
    row = next(iter(case.rows.values()))
    row.required_approvals = 2
    row.first_approved_by = uuid4()
    case.run.status = "WAITING_APPROVAL"
    case.run.waiting_approval_id = row.id
    case.session.scalar.side_effect = [case.run, None]
    case.service._authoritative_run_context = AsyncMock(return_value=case.graph.context)
    case.service._validate_checkpoint_interrupt = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(
        "packages.agent_runtime.runtime_service._run_result", lambda run: run.status
    )
    result = await case.service._resume_owned(
        case.graph.context, run_id=case.run.id, approval_id=row.id
    )
    assert result == "WAITING_APPROVAL"
    case.service._validate_checkpoint_interrupt.assert_not_awaited()
    case.session.commit.assert_not_awaited()


async def test_unknown_after_lost_claim_stops_following_approved_actions():
    case = Round()
    await case.start()
    for row in case.rows.values():
        row.decision_status = "APPROVED"
    done = await case.resume()
    first = next(iter(case.rows.values()))
    case.graph.context.permissions = {"workspace_read", "tool_run", "agent_run"}
    case.service.action_runtime = object()
    case.service._authoritative_run_context = AsyncMock(return_value=case.graph.context)
    approvals = case.service.approval_service
    approvals.claim_execution = AsyncMock(return_value=None)

    async def lost(*args):
        first.execution_status = "UNKNOWN_OUTCOME"
        return first

    approvals.get = lost
    result = await case.graph._execute_claimed_tools(done)
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert result["failure_code"] == "ACTION_RECONCILIATION_REQUIRED"
    approvals.claim_execution.assert_awaited_once_with(case.graph.context, first.id)


async def test_swapped_action_ids_are_rejected_before_claim():
    case = Round()
    await case.start()
    for row in case.rows.values():
        row.decision_status = "APPROVED"
    done = await case.resume()
    case.service.action_runtime = object()
    done["action_calls"][0]["approval_id"] = done["action_calls"][1]["approval_id"]
    with pytest.raises(AgentHubError, match="approved action has changed"):
        await case.graph._execute_claimed_tools(done)
    case.service.approval_service.claim_execution.assert_not_awaited()


async def test_evaluation_retains_single_decision_protocol():
    case = Round()
    case.graph.context.execution_origin = "EVALUATION"
    wait = await case.start()
    (payload,) = interrupt_payloads(wait)
    assert len(case.rows) == 1
    assert "approval_batch" not in payload


async def test_later_invalid_arguments_leave_no_partial_requests():
    case = Round()
    tool = ToolDefinition(
        "synthetic",
        uuid4(),
        "spec",
        "",
        {"type": "object"},
        ToolEffect.WRITE,
        ToolRisk.HIGH,
        ToolApprovalPolicy.ALWAYS,
        10,
    )
    calls = [
        {"name": "synthetic", "arguments": args, "invalid_code": None, "tool_call_id": str(i)}
        for i, args in enumerate([{}, {"requested_by": "forged"}])
    ]
    result = await case.graph.policy(
        {
            "tool_definitions": {"synthetic": tool},
            "approval_batch_version": 1,
            "pending_tool_calls": calls,
        }
    )
    assert result["failure_code"] == "TOOL_ARGUMENT_INVALID"
    assert not case.rows
