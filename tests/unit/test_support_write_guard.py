from types import SimpleNamespace

from packages.support.order_ownership import (
    ORDER_INTENT_CANCELLED,
    ORDER_INTENT_SUPERSEDED,
    ORDER_OWNERSHIP_MISMATCH,
)
from packages.support.structured_state import StructuredSupportState, SupportOrder, VerifiedCustomer
from packages.support.write_guard import (
    EXISTING_TICKET_REUSE_REQUIRED,
    WRITE_CONFIRMATION_REQUIRED,
    SupportWriteGuard,
)


def _fixture():
    state = StructuredSupportState(
        case_id="case", workspace_id="workspace", write_confirmation=True
    )
    state.bind_verified_customer(
        VerifiedCustomer("cust", "CR-1"),
        [SupportOrder("ORD-1001", "cust"), SupportOrder("ORD-2002", "cust")],
    )
    guard = SupportWriteGuard(state=state)

    def attempt(order, issue="屏幕闪烁"):
        return guard.check(
            context=SimpleNamespace(workspace_id="workspace"),
            agent_run_id="run",
            definition=SimpleNamespace(identity="create_ticket"),
            arguments={"order_id": order, "customer_ref": "CR-1", "subject": issue},
        )

    return state, attempt


def test_revised_issue_waits_for_confirmation_before_approval():
    state, attempt = _fixture()
    state.observe_user_turn(run_id="first", text="ORD-1001 的电池有问题。")
    state.observe_user_turn(run_id="second", text="不对，是 ORD-1001 的屏幕闪烁，给我建单。")
    assert attempt("ORD-1001").failure_code == WRITE_CONFIRMATION_REQUIRED
    state.observe_user_turn(run_id="third", text="换成 ORD-2002，确认建单。")
    assert attempt("ORD-1001").failure_code == ORDER_INTENT_SUPERSEDED
    assert attempt("ORD-2002").allowed


def test_additive_order_waits_and_cancelled_order_stays_blocked():
    state, attempt = _fixture()
    state.observe_user_turn(run_id="first", text="给 ORD-1001 建个工单。")
    state.observe_user_turn(run_id="second", text="还有 ORD-2002 也一起登记。")
    assert attempt("ORD-2002").failure_code == WRITE_CONFIRMATION_REQUIRED
    state.observe_user_turn(run_id="third", text="取消 ORD-2002，只建 ORD-1001。")
    assert attempt("ORD-1001").allowed
    assert attempt("ORD-2002").failure_code == ORDER_INTENT_CANCELLED
    assert attempt("ORD-3003").failure_code == ORDER_OWNERSHIP_MISMATCH


def test_open_issue_reuse_does_not_block_a_different_issue_on_the_same_order():
    state, attempt = _fixture()
    state.observe_authoritative_tickets([{
        "ticket_id": "ticket-1", "ticket_ref": "TK-1", "order_id": "ORD-1001",
        "customer_id": "cust", "subject": "屏幕闪烁", "status": "OPEN",
    }])
    assert attempt("ORD-1001", "屏幕闪烁！").failure_code == EXISTING_TICKET_REUSE_REQUIRED
    assert attempt("ORD-1001", "断续重启").allowed
    assert "ticket_issue_dimensions" in state.render_system_message().content
