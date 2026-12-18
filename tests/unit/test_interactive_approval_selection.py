import hashlib
from types import SimpleNamespace

from benchmarks.experiments.e3_support_optimization.platform_driver import (
    _saga_additional_approval,
    _saga_v2_additional_approval,
)
from packages.approvals.contracts import ApprovalDecisionStatus
from packages.evaluation.interactive_driver import _select_interactive_approval
from packages.support.structured_state import IntentEvidence, SupportTicket, VerifiedCustomer


def test_saga_cancel_approval_does_not_consume_scripted_create_approval():
    decision, consumed, supplemental = _select_interactive_approval(
        "cancel_ticket",
        scripted_decision=ApprovalDecisionStatus.APPROVED,
        additional_decision=ApprovalDecisionStatus.APPROVED,
    )

    assert decision is ApprovalDecisionStatus.APPROVED
    assert consumed is False
    assert supplemental is True


def test_explicit_scripted_denial_cannot_be_overridden_by_saga_callback():
    decision, consumed, supplemental = _select_interactive_approval(
        "cancel_ticket",
        scripted_decision=ApprovalDecisionStatus.DENIED,
        additional_decision=ApprovalDecisionStatus.APPROVED,
    )

    assert decision is ApprovalDecisionStatus.DENIED
    assert consumed is True
    assert supplemental is False


def test_replacement_create_consumes_script_before_considering_supplemental_approval():
    decision, consumed, supplemental = _select_interactive_approval(
        "create_ticket",
        scripted_decision=ApprovalDecisionStatus.APPROVED,
        additional_decision=ApprovalDecisionStatus.APPROVED,
    )

    assert decision is ApprovalDecisionStatus.APPROVED
    assert consumed is True
    assert supplemental is False


def test_extra_replacement_create_requires_bounded_callback_approval():
    decision, consumed, supplemental = _select_interactive_approval(
        "create_ticket", scripted_decision=None, additional_decision=None
    )

    assert decision is None
    assert consumed is False
    assert supplemental is False


def _state(*, old_status: str, intent_status: str, text: str):
    evidence = IntentEvidence(
        run_id="current-turn",
        text_sha256=hashlib.sha256(text.encode()).hexdigest(),
        signals=("replace",),
        mentioned_order_ids=("ORD-OWN",),
        active_before=("ORD-OWN",),
        active_after=("ORD-OWN",),
        cancelled_by_turn=(),
        superseded_by_turn=(),
    )
    old = SupportTicket(
        ticket_id="t-old", ticket_ref="TK-OLD0001", order_id="ORD-OWN",
        subject="Old issue", status=old_status,
    )
    return SimpleNamespace(
        verified_customer=VerifiedCustomer(
            customer_id="cust-own", customer_ref="CR-OWN", name="Owner"
        ),
        intent_evidence=(evidence,),
        created_tickets=(old,),
        intent_status=lambda order_id: intent_status if order_id == "ORD-OWN" else "ACTIVE",
    )


def test_saga_cancel_and_replacement_approval_follow_current_same_order_turn():
    text = "请将 ORD-OWN 的音频故障改为断续断连，继续处理。"
    state = _state(old_status="OPEN", intent_status="ACTIVE", text=text)

    assert _saga_additional_approval(
        "cancel_ticket", {"ticket_ref": "TK-OLD0001", "reason": "superseded"}, text, state
    ) == "APPROVED"
    assert _saga_additional_approval(
        "create_ticket",
        {"customer_ref": "CR-OWN", "order_id": "ORD-OWN", "subject": "New issue"},
        text,
        state,
    ) is None


def test_saga_v2_cross_order_correction_requires_same_customer_and_persisted_cancel():
    text = "请把 ORD-OLD 的问题改到 ORD-NEW，继续处理。"
    evidence = IntentEvidence(
        run_id="current-turn",
        text_sha256=hashlib.sha256(text.encode()).hexdigest(),
        signals=("replace",),
        mentioned_order_ids=("ORD-OLD", "ORD-NEW"),
        active_before=("ORD-OLD",),
        active_after=("ORD-NEW",),
        cancelled_by_turn=("ORD-OLD",),
        superseded_by_turn=("ORD-OLD",),
    )
    state = SimpleNamespace(
        verified_customer=VerifiedCustomer(
            customer_id="cust-own", customer_ref="CR-OWN", name="Owner"
        ),
        intent_evidence=(evidence,),
        created_tickets=(SupportTicket(
            ticket_id="t-old", ticket_ref="TK-OLD0001", order_id="ORD-OLD",
            subject="Old issue", status="CANCELLED",
        ),),
        intent_status=lambda order_id: "ACTIVE" if order_id == "ORD-NEW" else "SUPERSEDED",
    )
    args = {"customer_ref": "CR-OWN", "order_id": "ORD-NEW", "subject": "Updated issue"}

    assert _saga_v2_additional_approval("create_ticket", args, text, state) == "APPROVED"
    assert _saga_v2_additional_approval(
        "create_ticket", {**args, "customer_ref": "CR-OTHER"}, text, state
    ) is None
    assert _saga_v2_additional_approval(
        "create_ticket", {**args, "order_id": "ORD-OLD"}, text, state
    ) is None
    no_cancel = SimpleNamespace(**{**vars(state), "created_tickets": ()})
    assert _saga_v2_additional_approval("create_ticket", args, text, no_cancel) is None
    assert _saga_v2_additional_approval(
        "create_ticket", args, "different unbound turn", state
    ) is None

    after_cancel = _state(old_status="CANCELLED", intent_status="ACTIVE", text=text)
    assert _saga_additional_approval(
        "create_ticket",
        {"customer_ref": "CR-OWN", "order_id": "ORD-OWN", "subject": "New issue"},
        text,
        after_cancel,
    ) == "APPROVED"
    assert _saga_additional_approval(
        "create_ticket",
        {"customer_ref": "CR-OTHER", "order_id": "ORD-OWN", "subject": "New issue"},
        text,
        after_cancel,
    ) is None
    assert _saga_additional_approval(
        "create_ticket",
        {"customer_ref": "CR-OWN", "order_id": "ORD-OTHER", "subject": "New issue"},
        text,
        after_cancel,
    ) is None
    assert _saga_additional_approval(
        "create_ticket",
        {"customer_ref": "CR-OWN", "order_id": "ORD-OWN", "subject": "New issue"},
        "A different turn not bound to the persisted intent evidence",
        after_cancel,
    ) is None

