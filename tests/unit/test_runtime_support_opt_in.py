from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

import packages.agent_runtime.runtime_graph as runtime_graph_module
from packages.agent_runtime.events import AgentEventEmitter, AgentEventType
from packages.agent_runtime.frozen import FrozenAgentSpec
from packages.agent_runtime.runtime import _AgentRunGraph
from packages.approvals.contracts import ApprovalDecisionStatus, ApprovalExecutionStatus
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    RetryPolicy,
)
from packages.support.order_ownership import OrderOwnershipGuard
from packages.support.structured_state import (
    MODEL_STATE_CLOSING_MARKER,
    MODEL_STATE_MARKER,
    StructuredSupportState,
    SupportOrder,
    VerifiedCustomer,
)
from packages.tools.actions import ActionExecutionResult
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolRisk,
)

CUSTOMER = VerifiedCustomer("cust-1", "CR-1001", "林安")
ORDERS = (
    SupportOrder("ORD-1001", "cust-1", "路由器", "2026-10-08"),
    SupportOrder("ORD-2002", "cust-1", "路由器", "2026-11-03"),
)


def _state(workspace_id: str) -> StructuredSupportState:
    state = StructuredSupportState(case_id="case-1", workspace_id=workspace_id)
    state.bind_verified_customer(CUSTOMER, ORDERS)
    state.observe_authoritative_tickets(
        [
            {
                "ticket_id": "tkt-existing",
                "ticket_ref": "TK-EXIST",
                "customer_id": "cust-1",
                "order_id": "ORD-1001",
                "status": "OPEN",
            }
        ]
    )
    return state


def _frozen_spec(context_limit: int) -> FrozenAgentSpec:
    profile = ResolvedModelExecutionProfile(
        id=uuid4(),
        workspace_id=uuid4(),
        provider_credential_id=uuid4(),
        provider="test",
        model="test-model",
        temperature=Decimal("0"),
        max_tokens=1,
        timeout_seconds=Decimal("30"),
        capabilities=ModelCapabilities(max_context_tokens=context_limit),
    )
    return FrozenAgentSpec(
        model_plan=ResolvedModelExecutionPlan(
            primary=profile,
            retry_policy=RetryPolicy(),
        ),
        system_prompt="base system",
        prompt_version=1,
        runtime={},
    )


def _model_graph(
    *,
    requests: list[ModelRequest],
    state: StructuredSupportState,
    events: list[tuple],
    steps: list[tuple] | None = None,
    real_emitter: bool = False,
) -> _AgentRunGraph:
    graph = object.__new__(_AgentRunGraph)
    graph.sequence = 0
    graph.mode = "sync"
    workspace_id = state.workspace_id
    graph.context = SimpleNamespace(
        workspace_id=workspace_id,
        user_id="user-1",
        permissions={"agent_run", "workspace_read", "tool_run"},
    )
    graph.run = SimpleNamespace(
        id=uuid4(),
        workspace_id=UUID(workspace_id),
        agent_version_id=uuid4(),
        thread_id=None,
        input_text="取消订单 ORD-2002，只处理 ORD-1001。",
    )

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    responses = iter(["done-1", "done-2"])

    class _Gateway:
        async def generate_resolved(self, _context, _plan, request):
            requests.append(request)
            return ModelResponse(content=next(responses), provider="test", model="test-model")

    async def stop_if_requested():
        return None

    async def touch(*_args, **_kwargs):
        return None

    if not real_emitter:
        async def emit(event_type, data):
            events.append((event_type, data))

        graph._emit = emit

    async def step(*args):
        if steps is not None:
            steps.append(args)

    graph._stop_if_requested = stop_if_requested
    graph._touch_admitted_memories = touch
    graph.step = step
    graph.event_recorder = None
    graph.event_queue = None
    graph.model_round_count = 0
    graph.usage_records = []
    graph.service = SimpleNamespace(
        session_factory=lambda: _Session(),
        model_gateway_factory=lambda _session: _Gateway(),
        trace_sink=None,
        support_state_provider=lambda _run: state,
    )
    graph._runtime_context_budget = {
        "reserved_output_tokens": 1,
        "max_retrieval_tokens": 500,
        "max_tool_result_tokens": 500,
    }
    graph._context_limit = 20_000
    return graph


@pytest.mark.asyncio
async def test_support_state_metadata_survives_real_context_budget_event_validation() -> None:
    state = _state(str(uuid4()))
    requests: list[ModelRequest] = []
    steps: list[tuple] = []
    graph = _model_graph(
        requests=requests,
        state=state,
        events=[],
        steps=steps,
        real_emitter=True,
    )
    graph.emitter = AgentEventEmitter(
        run_id=str(graph.run.id),
        agent_version_id=str(graph.run.agent_version_id),
        request_id="support-state-event-validation",
    )
    graph.event_queue = asyncio.Queue()
    runtime = {
        "max_steps": 5,
        "context_budget": graph._runtime_context_budget,
        "max_cost_micro_usd": None,
    }
    input_state = {
        "messages": [
            ModelMessage(role="system", content="base system"),
            ModelMessage(role="user", content="只处理 ORD-1001。"),
        ],
        "spec": _frozen_spec(4_096),
        "runtime": runtime,
        "tool_definitions": {},
        "memory_message_count": 0,
        "history_message_count": 0,
        "model_round_count": 0,
        "usage_records": [],
    }

    await graph.model(input_state)

    queued = []
    while not graph.event_queue.empty():
        queued.append(graph.event_queue.get_nowait())
    context_event = next(
        event for event in queued if event.type is AgentEventType.CONTEXT_BUDGET
    )
    assert context_event.payload["model_round"] == 1
    assert "support_state" not in context_event.payload
    model_step = next(step for step in steps if step[0] == "MODEL")
    assert model_step[2]["support_state"]["injected"] is True
    assert model_step[2]["support_state"]["surfaced_counts"]["known_orders"] == 2
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_support_state_is_injected_before_gateway_and_not_retained_in_checkpoint() -> None:
    state = _state(str(uuid4()))
    requests: list[ModelRequest] = []
    events: list[tuple] = []
    steps: list[tuple] = []
    graph = _model_graph(requests=requests, state=state, events=events, steps=steps)
    runtime = {
        "max_steps": 5,
        "context_budget": graph._runtime_context_budget,
        "max_cost_micro_usd": None,
    }
    input_state = {
        "messages": [
            ModelMessage(role="system", content="base system"),
            ModelMessage(role="user", content="只处理 ORD-1001。"),
        ],
        "spec": _frozen_spec(4_096),
        "runtime": runtime,
        "tool_definitions": {},
        "memory_message_count": 0,
        "history_message_count": 0,
        "model_round_count": 0,
        "usage_records": [],
    }

    first = await graph.model(input_state)
    assert len(requests) == 1
    first_content = requests[0].messages[0].content
    assert first_content is not None
    assert first_content.count(MODEL_STATE_MARKER) == 1
    assert first_content.count(MODEL_STATE_CLOSING_MARKER) == 1
    assert '"ORD-1001"' in first_content
    assert "TK-EXIST" in first_content
    assert "取消订单 ORD-2002" not in first_content
    assert input_state["messages"][0].content == "base system"
    assert MODEL_STATE_MARKER not in input_state["messages"][0].content
    assert len(state.to_dict()["intent_evidence"]) == 1
    assert state.intent_status("ORD-9999") == "UNKNOWN"
    assert state.intent_status("ORD-2002") == "CANCELLED"
    support_metadata = next(
        step[2]["support_state"] for step in steps if step[0] == "MODEL"
    )
    assert support_metadata["injected"] is True
    assert support_metadata["surfaced_counts"] == {
        "verified_customer": 1,
        "known_orders": 2,
        "existing_tickets": 1,
        "active_order_intents": 1,
        "cancelled_intents": 1,
        "superseded_intents": 0,
        "created_tickets": 0,
    }
    assert all("support_state" not in data for _event_type, data in events)

    second_state = {**input_state, **first}
    second_state["runtime"] = runtime
    second_state["spec"] = input_state["spec"]
    await graph.model(second_state)
    assert len(requests) == 2
    second_content = requests[1].messages[0].content
    assert second_content is not None
    assert second_content.count(MODEL_STATE_MARKER) == 1
    assert second_content.count(MODEL_STATE_CLOSING_MARKER) == 1
    assert second_state["messages"][0].content == "base system"
    assert len(state.to_dict()["intent_evidence"]) == 1


@pytest.mark.asyncio
async def test_runtime_read_hook_records_only_scoped_observations() -> None:
    workspace_id = str(uuid4())
    state = _state(workspace_id)
    graph = object.__new__(_AgentRunGraph)
    graph.sequence = 0
    graph.run = SimpleNamespace(id=uuid4(), workspace_id=UUID(workspace_id), thread_id=None)
    graph.context = SimpleNamespace(workspace_id=workspace_id, permissions={"tool_run"})
    graph.service = SimpleNamespace(support_state_provider=lambda _run: state)
    graph.usage_records = []
    graph._stop_if_requested = lambda: _async_none()

    async def emit(*_args, **_kwargs):
        return None

    async def published_read(_state, _call, **_kwargs):
        return ToolResult.success(
            {
                "customer_ref": "CR-1001",
                "orders": [
                    ORDERS[0].to_dict(),
                    ORDERS[1].to_dict(),
                    {
                        "order_id": "ORD-3003",
                        "customer_id": "cust-1",
                        "product": "摄像头",
                        "ordered_at": "2026-11-20",
                    },
                ],
                "tickets": [
                    {
                        "ticket_id": "tkt-3",
                        "ticket_ref": "TK-0003",
                        "customer_id": "cust-1",
                        "order_id": "ORD-3003",
                        "status": "OPEN",
                    },
                    {
                        "ticket_id": "tkt-foreign",
                        "ticket_ref": "TK-FOREIGN",
                        "customer_id": "cust-2",
                        "order_id": "ORD-FOREIGN",
                        "status": "OPEN",
                    },
                ],
            }
        )

    async def record_artifacts(*_args, **_kwargs):
        return None

    steps: list[tuple] = []

    async def step(*args):
        steps.append(args)
        return None

    graph._emit = emit
    graph._execute_published_read = published_read
    graph._record_artifacts = record_artifacts
    graph.step = step
    read_state = {
        "pending_tool_calls": [
            {
                "name": "query_customer",
                "tool_call_id": "call-1",
                "arguments": {"customer_ref": "CR-1001"},
            }
        ],
        "executed_observations": {},
        "usage_records": [],
        "runtime": {"max_parallel_reads": 1, "max_cost_micro_usd": None},
        "tool_definitions": {},
    }

    update = await graph.read_execute(read_state)
    assert "call-1" in update["executed_observations"]
    assert {order.order_id for order in state.known_orders} == {
        "ORD-1001",
        "ORD-2002",
        "ORD-3003",
    }
    assert {ticket.key for ticket in state.existing_tickets} == {
        "tkt-existing",
        "tkt-3",
    }
    assert steps[-1][0:2] == ("TOOL_EXECUTE", "SUCCEEDED")


async def _async_none():
    return None


def _action_definition() -> ToolDefinition:
    return ToolDefinition(
        identity="create_ticket",
        revision_id=uuid4(),
        spec_hash="spec-hash",
        description="Create a ticket",
        input_schema={"type": "object"},
        effect=ToolEffect.WRITE,
        risk_level=ToolRisk.HIGH,
        approval_policy=ToolApprovalPolicy.ALWAYS,
        timeout_seconds=30,
    )


def _approval(
    *,
    approval_id,
    run_id,
    agent_version_id,
    execution_status,
    canonical_arguments,
    safe_result=None,
    failure_code=None,
    safe_failure_message=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=approval_id,
        run_id=run_id,
        agent_version_id=agent_version_id,
        logical_action_id="logical-action",
        tool_revision_id=uuid4(),
        tool_identity="create_ticket",
        decision_status=ApprovalDecisionStatus.APPROVED,
        execution_status=execution_status,
        canonical_arguments=canonical_arguments,
        safe_result=safe_result,
        failure_code=failure_code,
        safe_failure_message=safe_failure_message,
    )


def _action_graph(
    *,
    state: StructuredSupportState,
    approval: SimpleNamespace,
    claimed_arguments: dict,
    action_result: ActionExecutionResult,
    events: list[str],
    steps: list[tuple],
):
    graph = object.__new__(_AgentRunGraph)
    graph.sequence = 0
    graph.context = SimpleNamespace(
        workspace_id=state.workspace_id,
        user_id="user-1",
        permissions={"agent_run", "workspace_read", "tool_run"},
    )
    graph.run = SimpleNamespace(
        id=approval.run_id,
        workspace_id=UUID(state.workspace_id),
        agent_version_id=approval.agent_version_id,
        thread_id=None,
    )

    guard = OrderOwnershipGuard(
        state=state,
        binding_provider=lambda _ctx: {
            "customer": CUSTOMER.to_dict(),
            "orders": [order.to_dict() for order in ORDERS],
        },
    )
    original_check = guard.check

    async def checked_check(**kwargs):
        events.append("guard")
        return await original_check(**kwargs)

    guard.check = checked_check

    class ApprovalService:
        async def claim_execution(self, _context, _approval_id):
            events.append("claim")
            return SimpleNamespace(
                canonical_arguments=claimed_arguments,
                idempotency_key="idempotency-key",
            )

        async def complete_execution(self, _context, approval_id, *, status, **kwargs):
            events.append(f"complete:{status.value}")
            return _approval(
                approval_id=approval_id,
                run_id=approval.run_id,
                agent_version_id=approval.agent_version_id,
                execution_status=status,
                canonical_arguments=claimed_arguments,
                safe_result=kwargs.get("safe_result"),
                failure_code=kwargs.get("failure_code"),
                safe_failure_message=kwargs.get("safe_failure_message"),
            )

        async def get(self, _context, _approval_id):
            raise AssertionError("unexpected approval read")

    class ActionRuntime:
        async def execute(self, *_args, **_kwargs):
            events.append("execute")
            return action_result

    async def load_resume_approval(_context, _run, _approval_id):
        return approval

    async def authoritative_context(context, _run):
        return context

    async def step(kind, status, metadata):
        steps.append((kind, status, metadata))
        return None

    graph.service = SimpleNamespace(
        action_runtime=ActionRuntime(),
        approval_service=ApprovalService(),
        trace_sink=None,
        support_state_provider=lambda _run: state,
        order_ownership_guard_provider=lambda _run: guard,
        _load_resume_approval=load_resume_approval,
        _authoritative_run_context=authoritative_context,
    )
    graph._action_permissions_intact = lambda _definition, _approval: True
    graph.step = step
    graph._stop_if_requested = _async_none
    graph._runtime_context_budget = {}
    return graph


def _patch_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    async def start_span(*_args, **_kwargs):
        return object()

    async def end_span(*_args, **_kwargs):
        return None

    monkeypatch.setattr(runtime_graph_module, "_safe_start_span", start_span)
    monkeypatch.setattr(runtime_graph_module, "_safe_end_span", end_span)


def _action_state(approval_id) -> dict:
    return {
        "tool_definitions": {"create_ticket": _action_definition()},
        "action_calls": [
            {
                "call": {
                    "name": "create_ticket",
                    "tool_call_id": "call-1",
                    "arguments": {"order_id": "ORD-1001"},
                },
                "approval_id": str(approval_id),
            }
        ],
    }


@pytest.mark.asyncio
async def test_guard_claims_first_then_blocks_write_and_records_safe_action_reason(
    monkeypatch,
) -> None:
    _patch_spans(monkeypatch)
    workspace_id = str(uuid4())
    state = _state(workspace_id)
    state.observe_user_turn(run_id="turn-1", text="先给 ORD-1001 建单。")
    state.observe_user_turn(run_id="turn-2", text="不对，换成 ORD-2002 的电问题。")
    approval_id = uuid4()
    run_id = uuid4()
    approval = _approval(
        approval_id=approval_id,
        run_id=run_id,
        agent_version_id=uuid4(),
        execution_status=ApprovalExecutionStatus.NOT_STARTED,
        canonical_arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001"},
    )
    events: list[str] = []
    steps: list[tuple] = []
    graph = _action_graph(
        state=state,
        approval=approval,
        claimed_arguments={
            "customer_ref": "CR-1001",
            "order_id": "ORD-1001",
            "subject": "无法开机",
        },
        action_result=ActionExecutionResult.succeeded({"ticket_id": "must-not-write"}),
        events=events,
        steps=steps,
    )

    update = await graph.action_execute(_action_state(approval_id))

    assert events == ["claim", "guard", "complete:FAILED"]
    result = update["executed_observations"]["call-1"]
    assert result.error_code == "ORDER_INTENT_SUPERSEDED"
    assert result.approval_execution == "FAILED"
    action_step = next(step for step in steps if step[0] == "ACTION")
    assert action_step[1] == "FAILED"
    item = action_step[2]["action_results"][0]
    assert item["error_code"] == "ORDER_INTENT_SUPERSEDED"
    assert item["guard_decision"] == {
        "allowed": False,
        "failure_code": "ORDER_INTENT_SUPERSEDED",
        "cause": "intent_superseded",
    }
    serialized = str(action_step[2])
    assert "ORD-1001" not in serialized
    assert "CR-1001" not in serialized
    assert state.guard_decisions[-1].approval_id == str(approval_id)
    assert state.guard_decisions[-1].allowed is False


@pytest.mark.asyncio
async def test_allowed_action_updates_created_tickets_after_success(monkeypatch) -> None:
    _patch_spans(monkeypatch)
    workspace_id = str(uuid4())
    state = _state(workspace_id)
    approval_id = uuid4()
    run_id = uuid4()
    approval = _approval(
        approval_id=approval_id,
        run_id=run_id,
        agent_version_id=uuid4(),
        execution_status=ApprovalExecutionStatus.NOT_STARTED,
        canonical_arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001"},
    )
    events: list[str] = []
    steps: list[tuple] = []
    ticket = {
        "ticket_id": "tkt-live",
        "ticket_ref": "TK-LIVE",
        "customer_id": "cust-1",
        "customer_ref": "CR-1001",
        "status": "OPEN",
    }
    graph = _action_graph(
        state=state,
        approval=approval,
        claimed_arguments={
            "customer_ref": "CR-1001",
            "order_id": "ORD-1001",
            "subject": "无法开机",
        },
        action_result=ActionExecutionResult.succeeded(ticket),
        events=events,
        steps=steps,
    )

    update = await graph.action_execute(_action_state(approval_id))

    assert events == ["claim", "guard", "execute", "complete:SUCCEEDED"]
    assert update["executed_observations"]["call-1"].status.value == "SUCCESS"
    assert [row.key for row in state.created_tickets] == ["tkt-live"]
    assert state.intent_status("ORD-1001") == "UNKNOWN"


@pytest.mark.asyncio
async def test_terminal_success_replay_reconciles_state_without_dispatch(monkeypatch) -> None:
    _patch_spans(monkeypatch)
    workspace_id = str(uuid4())
    state = _state(workspace_id)
    approval_id = uuid4()
    run_id = uuid4()
    ticket = {
        "ticket_id": "tkt-recovered",
        "ticket_ref": "TK-RECOVERED",
        "customer_id": "cust-1",
        "customer_ref": "CR-1001",
        "status": "OPEN",
    }
    canonical = {
        "customer_ref": "CR-1001",
        "order_id": "ORD-1001",
        "subject": "无法开机",
    }
    approval = _approval(
        approval_id=approval_id,
        run_id=run_id,
        agent_version_id=uuid4(),
        execution_status=ApprovalExecutionStatus.SUCCEEDED,
        canonical_arguments=canonical,
        safe_result=ticket,
    )
    events: list[str] = []
    steps: list[tuple] = []
    graph = _action_graph(
        state=state,
        approval=approval,
        claimed_arguments=canonical,
        action_result=ActionExecutionResult.succeeded({"ticket_id": "must-not-run"}),
        events=events,
        steps=steps,
    )

    update = await graph.action_execute(_action_state(approval_id))

    assert events == []
    assert update["executed_observations"]["call-1"].status.value == "SUCCESS"
    assert [row.key for row in state.created_tickets] == ["tkt-recovered"]
