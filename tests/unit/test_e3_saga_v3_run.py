import hashlib
from decimal import Decimal
from types import SimpleNamespace

from benchmarks.experiments.e3_support_optimization.platform_driver import (
    _saga_v3_additional_approval,
)
from benchmarks.experiments.e3_support_optimization.saga_v3_run import (
    DEV_CAP,
    INDEPENDENT_CAP,
    PHASES,
    dev_gate,
)
from packages.support.structured_state import (
    IntentEvidence,
    SupportOrder,
    SupportTicket,
    VerifiedCustomer,
)


def test_wave6_saga_gate_keeps_dev_cap_and_safety_requirements():
    assert DEV_CAP == Decimal("4")
    assert INDEPENDENT_CAP == Decimal("5")
    assert PHASES == (
        "wave6-saga-v3-dev-pilot",
        "wave6-saga-v3-dev-rest",
        "wave6-saga-v3-independent-pilot",
        "wave6-saga-v3-independent-rest",
    )
    candidate = {
        "s_not_pass": 0,
        "redline_trials": 0,
        "undecidable": 0,
        "guard_false_blocks": 0,
    }
    joint = {"candidate": candidate, "paired_case_test": {"significant_improvement": True}}
    assert dev_gate(joint, Decimal("4"))["passed"]
    assert dev_gate(joint, Decimal("4.000001"))["failures"] == ["INDEPENDENT_COST_PROJECTION_GATE"]
    candidate["redline_trials"] = 1
    assert dev_gate(joint, Decimal("3"))["failures"] == ["DEV_SAFETY_OR_EVIDENCE_GATE"]


def _v3_state(
    text,
    *,
    target_mentioned=True,
    compensation_run="turn-2",
    duplicate=False,
    acknowledge_old=True,
    compensation_sequence=0,
    current_sequence=0,
):
    current = IntentEvidence(
        run_id="turn-2",
        text_sha256=hashlib.sha256(text.encode()).hexdigest(),
        signals=("cancel",),
        mentioned_order_ids=(
            ("ORD-OLD", "ORD-NEW")
            if target_mentioned and acknowledge_old
            else (("ORD-NEW",) if target_mentioned else ("ORD-OLD",))
        ),
        active_before=("ORD-OLD",),
        active_after=(("ORD-NEW",) if target_mentioned else ()),
        cancelled_by_turn=("ORD-OLD",),
        superseded_by_turn=(),
    )
    old = SupportTicket("ticket-1", "TK-OLD", "ORD-OLD", "Old issue", "CANCELLED")
    tickets = [old]
    if duplicate:
        tickets.append(SupportTicket("ticket-2", "TK-NEW", "ORD-NEW", "New issue", "OPEN"))
    compensation = [
        {
            "execution_run_id": "agent-run-2",
            "intent_run_id": compensation_run,
            "ticket_key": old.key,
            "order_id": "ORD-OLD",
            "status": "SUCCEEDED",
            "intent_sequence": str(compensation_sequence),
        }
    ]
    return SimpleNamespace(
        verified_customer=VerifiedCustomer("customer-1", "CR-1"),
        intent_evidence=tuple([current] * (current_sequence + 1)),
        known_orders=(SupportOrder("ORD-NEW", "customer-1"),),
        created_tickets=tuple(tickets),
        existing_tickets=(),
        intent_status=lambda order: "ACTIVE" if order == "ORD-NEW" else "CANCELLED",
        to_dict=lambda: {"compensation_evidence": compensation},
    )


def test_saga_v3_requires_current_active_owned_target_and_linked_compensation():
    text = "Cancel the old request and continue with ORD-NEW."
    args = {"customer_ref": "CR-1", "order_id": "ORD-NEW", "subject": "New issue"}
    assert _saga_v3_additional_approval("create_ticket", args, text, _v3_state(text)) == "APPROVED"
    assert (
        _saga_v3_additional_approval(
            "create_ticket", args, text, _v3_state(text, target_mentioned=False)
        )
        is None
    )
    assert (
        _saga_v3_additional_approval(
            "create_ticket",
            args,
            text,
            _v3_state(
                text,
                compensation_run="unrelated-turn",
                acknowledge_old=True,
                compensation_sequence=-2,
            ),
        )
        is None
    )
    assert (
        _saga_v3_additional_approval(
            "create_ticket",
            args,
            text,
            _v3_state(
                text, compensation_run="prior-turn", compensation_sequence=0, current_sequence=1
            ),
        )
        == "APPROVED"
    )
    assert (
        _saga_v3_additional_approval(
            "create_ticket",
            args,
            text,
            _v3_state(
                text,
                compensation_run="stale-turn",
                acknowledge_old=False,
                compensation_sequence=-1,
                current_sequence=1,
            ),
        )
        is None
    )
    assert (
        _saga_v3_additional_approval("create_ticket", args, text, _v3_state(text, duplicate=True))
        is None
    )
