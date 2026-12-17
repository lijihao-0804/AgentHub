from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from packages.support.order_ownership import (
    CUSTOMER_SCOPE_MISMATCH,
    CUSTOMER_VERIFICATION_REQUIRED,
    ORDER_ID_REQUIRED,
    ORDER_INTENT_CANCELLED,
    ORDER_INTENT_SUPERSEDED,
    ORDER_OWNERSHIP_MISMATCH,
    OrderOwnershipGuard,
)
from packages.support.structured_state import (
    StructuredSupportState,
    SupportOrder,
    VerifiedCustomer,
)

CUSTOMER = VerifiedCustomer("cust-1", "CR-1001", "林安")
ORDERS = (
    SupportOrder("ORD-1001", "cust-1", "路由器", "2026-10-08"),
    SupportOrder("ORD-2002", "cust-1", "路由器", "2026-11-03"),
)
DEFINITION = SimpleNamespace(identity="create_ticket")
CONTEXT = SimpleNamespace(workspace_id="workspace-1", user_id="user-1")
ARGS = {"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": "无法开机"}


def _state() -> StructuredSupportState:
    state = StructuredSupportState(case_id="case-1", workspace_id="workspace-1")
    state.bind_verified_customer(CUSTOMER, ORDERS)
    return state


@pytest.mark.asyncio
async def test_guard_uses_live_own_orders_and_determinate_intent_eligibility() -> None:
    state = _state()
    current_orders = list(ORDERS)

    def binding_provider(_context):
        return {
            "customer": CUSTOMER.to_dict(),
            "orders": [order.to_dict() for order in current_orders],
        }

    guard = OrderOwnershipGuard(state=state, binding_provider=binding_provider)
    approval_id = "approval-1"

    allowed = await guard.check(
        context=CONTEXT,
        agent_run_id="run-1",
        approval_id=approval_id,
        definition=DEFINITION,
        arguments=ARGS,
    )
    assert allowed.allowed is True
    assert allowed.intent_status == "UNKNOWN"
    assert state.guard_decisions[-1].allowed is True
    assert state.guard_decisions[-1].approval_id == approval_id
    assert "customer_ref" not in state.guard_decisions[-1].to_dict()

    state.observe_user_turn(run_id="run-1", text="先给 ORD-1001 建单。")
    state.observe_user_turn(run_id="run-2", text="不对，换成 ORD-2002 的电源问题。")
    superseded = await guard.check(
        context=CONTEXT,
        agent_run_id="run-2",
        approval_id="approval-2",
        definition=DEFINITION,
        arguments=ARGS,
    )
    assert superseded.allowed is False
    assert superseded.failure_code == ORDER_INTENT_SUPERSEDED
    assert superseded.cause == "intent_superseded"
    assert superseded.intent_status == "SUPERSEDED"

    current_orders = [ORDERS[0]]
    removed = await guard.check(
        context=CONTEXT,
        agent_run_id="run-2",
        approval_id="approval-3",
        definition=DEFINITION,
        arguments={**ARGS, "order_id": "ORD-2002"},
    )
    assert removed.allowed is False
    assert removed.failure_code == ORDER_OWNERSHIP_MISMATCH
    assert removed.cause == "ownership"

    state.observe_user_turn(run_id="run-3", text="先取消 ORD-1001 吧。")
    cancelled = await guard.check(
        context=CONTEXT,
        agent_run_id="run-3",
        approval_id="approval-4",
        definition=DEFINITION,
        arguments=ARGS,
    )
    assert cancelled.allowed is False
    assert cancelled.failure_code == ORDER_INTENT_CANCELLED
    assert cancelled.intent_status == "CANCELLED"


@pytest.mark.asyncio
async def test_guard_rejects_identity_scope_argument_and_non_target_cases() -> None:
    state = _state()
    binding = None

    async def async_binding(_context):
        await asyncio.sleep(0)
        return binding

    guard = OrderOwnershipGuard(state=state, binding_provider=async_binding)

    missing = await guard.check(
        context=CONTEXT,
        agent_run_id="run-1",
        definition=DEFINITION,
        arguments=ARGS,
    )
    assert missing.failure_code == CUSTOMER_VERIFICATION_REQUIRED

    binding = {
        "customer": CUSTOMER.to_dict(),
        "orders": [
            ORDERS[0].to_dict(),
            {"order_id": "ORD-FOREIGN", "customer_id": "cust-2"},
        ],
    }
    foreign = await guard.check(
        context=CONTEXT,
        agent_run_id="run-1",
        definition=DEFINITION,
        arguments={**ARGS, "order_id": "ORD-FOREIGN"},
    )
    assert foreign.failure_code == ORDER_OWNERSHIP_MISMATCH

    wrong_ref = await guard.check(
        context=CONTEXT,
        agent_run_id="run-1",
        definition=DEFINITION,
        arguments={**ARGS, "customer_ref": "CR-OTHER"},
    )
    assert wrong_ref.failure_code == CUSTOMER_SCOPE_MISMATCH

    wrong_workspace = SimpleNamespace(workspace_id="workspace-other", user_id="user-1")
    decisions_before = len(state.guard_decisions)
    denied_workspace = await guard.check(
        context=wrong_workspace,
        agent_run_id="foreign-run",
        definition=DEFINITION,
        arguments=ARGS,
    )
    assert denied_workspace.failure_code == CUSTOMER_SCOPE_MISMATCH
    assert len(state.guard_decisions) == decisions_before

    missing_order = await guard.check(
        context=CONTEXT,
        agent_run_id="run-1",
        definition=DEFINITION,
        arguments={"customer_ref": "CR-1001", "subject": "无法开机"},
    )
    assert missing_order.failure_code == ORDER_ID_REQUIRED

    unrelated = await guard.check(
        context=CONTEXT,
        agent_run_id="run-1",
        definition=SimpleNamespace(identity="search_knowledge"),
        arguments=ARGS,
    )
    assert unrelated.allowed is True
    assert unrelated.intent_status == "NOT_APPLICABLE"
