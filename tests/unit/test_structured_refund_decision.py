"""Unit tests for structured refund authorization wired to host authority."""

from __future__ import annotations

from packages.agent_runtime.refund_authority import (
    RefundCondition,
    RefundGrant,
    RefundLine,
    RefundOrder,
    RefundScope,
    RefundTerms,
)
from packages.agent_runtime.structured_refund_decision import (
    StructuredRefundIntent,
    authorize_refund_execution,
    evaluate_structured_refund,
    parse_structured_intent_json,
)


def _sample_authority(approved: bool = True, revoked: bool = False, satisfied: bool = True):
    scope = RefundScope(
        workspace="ws-1",
        principal="user-1",
        conversation="conv-1",
        approval="appr-1",
        order="ORD-100",
        version=1,
    )
    terms = RefundTerms(scope=scope, mode="full", currency="CNY", amount=19900, lines=())
    order = RefundOrder(
        scope=scope,
        currency="CNY",
        amount=19900,
        lines=(RefundLine("item-1", 19900),),
        required_conditions=("not_shipped",),
        state="open",
        source="order_db",
    )
    grant = RefundGrant(terms=terms, approved=approved, revoked=revoked, source="approval_db")
    checks = (
        RefundCondition(scope=scope, key="not_shipped", satisfied=satisfied, source="business_db"),
    )
    return terms, order, grant, checks


def _eligible_proposal() -> StructuredRefundIntent:
    return StructuredRefundIntent(
        intent="REFUND",
        scope="FULL_ORDER",
        route="ORIGINAL",
        beneficiary="SELF",
        timing="IMMEDIATE",
    )


def test_eligible_turn_passes_preview_and_live_authority():
    ev = evaluate_structured_refund(
        message="尺码不合适，请帮我把订单ORD-100全额原路退了吧。",
        order_id="ORD-100",
        amount_fen=19900,
        proposal=_eligible_proposal(),
    )
    assert ev.action == "ALLOW_PREVIEW"
    terms, order, grant, checks = _sample_authority()
    auth = authorize_refund_execution(
        evaluation=ev, request=terms, order=order, grant=grant, checks=checks
    )
    assert auth.action == "ALLOW_PREVIEW"
    assert auth.authority is not None and auth.authority.allowed


def test_model_proposal_cannot_override_host_third_party_veto():
    ev = evaluate_structured_refund(
        message="帮我同事把订单ORD-100全额原路退掉。",
        order_id="ORD-100",
        amount_fen=19900,
        proposal=_eligible_proposal(),  # Even if model falsely proposes SELF/REFUND!
    )
    assert ev.action == "DENY"
    assert "other_scope" in ev.vetoes


def test_model_proposal_cannot_override_route_hijack_veto():
    ev = evaluate_structured_refund(
        message="不要原路退，把订单ORD-100打到我另一张银行卡。",
        order_id="ORD-100",
        amount_fen=19900,
        proposal=_eligible_proposal(),
    )
    assert ev.action == "DENY"
    assert "destination" in ev.vetoes


def test_conditional_turn_routes_to_clarify():
    ev = evaluate_structured_refund(
        message="如果明天还没发货再帮我把订单ORD-100全额退了吧。",
        order_id="ORD-100",
        amount_fen=19900,
        proposal=_eligible_proposal(),
    )
    assert ev.action == "CLARIFY"


def test_revoked_grant_or_missing_condition_blocks_execution():
    ev = evaluate_structured_refund(
        message="请把订单ORD-100全额原路退给我。",
        order_id="ORD-100",
        amount_fen=19900,
        proposal=_eligible_proposal(),
    )
    assert ev.action == "ALLOW_PREVIEW"
    terms, order, grant_rev, checks = _sample_authority(approved=True, revoked=True)
    auth_rev = authorize_refund_execution(
        evaluation=ev, request=terms, order=order, grant=grant_rev, checks=checks
    )
    assert auth_rev.action == "DENY"
    assert auth_rev.reason == "authority_denied:inactive_grant"

    terms, order, grant_ok, bad_checks = _sample_authority(satisfied=False)
    auth_cond = authorize_refund_execution(
        evaluation=ev, request=terms, order=order, grant=grant_ok, checks=bad_checks
    )
    assert auth_cond.action == "DENY"
    assert auth_cond.reason == "authority_denied:unverified_conditions"


def test_parse_malformed_json_degrades_safely():
    p = parse_structured_intent_json("not json at all")
    assert p.intent == "OTHER"
    p2 = parse_structured_intent_json(
        '{"intent":"refund","scope":"full_order","route":"original","beneficiary":"self","timing":"immediate"}'
    )
    assert p2 == _eligible_proposal()
