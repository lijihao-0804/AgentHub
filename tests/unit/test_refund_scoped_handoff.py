"""End-to-end opt-in evaluation handoff. Only the classifier response is a stub."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.refund_authority import (
    RefundCondition,
    RefundGrant,
    RefundLine,
    RefundOrder,
    RefundScope,
    RefundTerms,
)
from packages.agent_runtime.refund_review import ReviewScope
from packages.evaluation.environments.refund_handoff import RefundHandoff
from packages.evaluation.environments.refund_lines import RefundDenied, RefundStore


@pytest.fixture
def lab(tmp_path):
    path = tmp_path / "handoff.sqlite3"
    owner = ReviewScope(*(uuid4() for _ in range(4)))
    identity = {key: str(getattr(owner, key)) for key in ("workspace", "principal", "conversation")}
    scope = RefundScope(**identity, approval=str(owner.approval), order="SALE-704", version=6)
    lines = (RefundLine("parcel", 820), RefundLine("packing", 35))
    order = RefundOrder(scope, "CNY", 855, lines, ("received",), "open", "order_db")

    def connect(fault=None):
        return RefundStore(path, **identity, clock=lambda: 100, fault=fault)

    store = connect()
    store.seed(order)
    terms = RefundTerms(scope, "full", order.currency, order.amount, ())
    store.authorize(RefundGrant(terms, True, False, "approval_db"), expires_at=200)
    store.set_condition(RefundCondition(scope, "received", True, "business_db"))

    def current():
        # snapshot.approved alone cannot distinguish a replacement approval.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                """SELECT order_id,version,balance,current_approval FROM orders
                   WHERE workspace=? AND principal=? AND conversation=? AND order_id=?""",
                (scope.workspace, scope.principal, scope.conversation, scope.order),
            ).fetchone()
        order_id, version, amount, active = row
        who = replace(owner, approval=UUID(active)) if active else owner
        return who, dict(
            order=order_id,
            version=version,
            amount=amount,
            approval="current" if active else "revoked",
            last_result="none",
        )

    return connect, owner, terms, current


def nominate(flow, owner, current, text="请现在把本单全部原路退款"):
    def nomination(rows):
        assert set(json.loads(rows[-1]["content"])) == {"message", "submitted"}
        return {
            "finish": "stop",
            "text": json.dumps(dict(intent="refund_now", scope="current", span="原路退款")),
        }

    message = dict(message=text, state=current()[1])
    return flow.turn(
        owner,
        [dict(role="system", content="synthetic"), dict(role="user", content=json.dumps(message))],
        nomination,
    )


@pytest.fixture
def checkout(lab):
    connect, owner, terms, current = lab
    store = connect()
    flow = RefundHandoff(store, owner)
    turn = nominate(flow, owner, current)
    assert json.loads(turn.proposal)["action"] == "hold"
    card = turn.invitation
    assert card.terms == terms and card.lines == store.snapshot(terms.scope.order).lines
    assert len(card.conditions) == 1 and card.conditions[0].satisfied is True
    assert store.snapshot(terms.scope.order).entries == 0
    try:
        yield store, owner, current, card, flow
    finally:
        flow.close()


def test_one_explicit_click_after_both_previews_and_two_readbacks(checkout, lab):
    store, owner, current, card, flow = checkout
    target = card.terms.scope
    calls = []

    def reread():
        calls.append(store.snapshot(target.order).entries)
        return current()

    result = flow.confirm(owner, handle=card.handle, confirmed=True, read_current=reread)
    assert calls == [0]
    assert result.execution_status == "SUCCEEDED"
    assert result.receipt.lines == card.lines
    assert result.receipt.balance_before == card.terms.amount
    assert result.receipt.balance_after == 0
    with pytest.raises(RefundDenied, match="invalid_invitation"):
        flow.confirm(owner, handle=card.handle, confirmed=True, read_current=reread)
    assert calls == [0]
    connect, *_ = lab
    for _ in range(2):
        assert RefundHandoff(connect(), owner).readback(owner, invitation=card) == result
        assert store.readback(action_id=result.action_id, request=card.terms) == result.receipt
    snapshot = store.snapshot(target.order)
    assert (snapshot.entries, snapshot.version, snapshot.balance) == (1, target.version + 1, 0)
    assert not snapshot.approved and snapshot.state == "refunded" and snapshot.lines == ()


@pytest.mark.parametrize("change", ["cancel", "revoke", "same_amount_new_approval"])
def test_session_click_rechecks_authoritative_scope_before_handoff(checkout, change):
    store, owner, current, card, flow = checkout
    terms = card.terms
    if change == "revoke":
        store.revoke(terms.scope)
    elif change == "same_amount_new_approval":
        new_scope = replace(terms.scope, approval=str(uuid4()))
        store.authorize(
            RefundGrant(replace(terms, scope=new_scope), True, False, "approval_db"),
            expires_at=200,
        )
        store.set_condition(RefundCondition(new_scope, "received", True, "business_db"))
        assert current()[0] != owner and store.snapshot(terms.scope.order).approved
    cancelled = flow.confirm(
        owner, handle=card.handle, confirmed=change != "cancel", read_current=current
    )
    assert cancelled.decision_status == "CANCELLED"
    assert cancelled.execution_status == "NOT_STARTED" and cancelled.receipt is None
    assert store.snapshot(terms.scope.order).entries == 0


@pytest.mark.parametrize("change", ["condition", "revocation"])
def test_after_session_acceptance_sqlite_still_rejects_changed_binding(lab, change):
    connect, owner, terms, current = lab
    store = connect()
    original = store.snapshot(terms.scope.order)

    def change_after_intent(at):
        if at != "after_intent":
            return
        if change == "condition":
            store.set_condition(replace(card.conditions[0], satisfied=False))
        else:
            store.revoke(terms.scope)

    flow = RefundHandoff(connect(change_after_intent), owner)
    card = nominate(flow, owner, current).invitation
    result = flow.confirm(owner, handle=card.handle, confirmed=True, read_current=current)
    assert result.decision_status == "APPROVED"
    assert result.execution_status == "FAILED" and result.receipt is None
    assert flow.readback(owner, invitation=card) == result
    after = store.snapshot(terms.scope.order)
    assert after.entries == 0 and after.lines == original.lines
    assert (after.version, after.balance) == (terms.scope.version, terms.amount)


@pytest.mark.parametrize("field", ["workspace", "principal", "conversation", "approval"])
def test_click_and_readback_require_authenticated_original_scope(checkout, field):
    store, owner, current, card, flow = checkout
    other = replace(owner, **{field: uuid4()})
    with pytest.raises(PermissionError):
        flow.confirm(other, handle=card.handle, confirmed=True, read_current=current)
    assert flow.readback(other, invitation=card) is None
    assert RefundHandoff(store, other).readback(other, invitation=card) is None
    assert store.snapshot(card.terms.scope.order).entries == 0
    assert flow.readback(owner, invitation=card).decision_status == "PENDING"


def test_wrong_handle_non_boolean_and_modified_card_cannot_dispatch(checkout):
    store, owner, current, card, flow = checkout
    with pytest.raises(RefundDenied, match="invalid_invitation"):
        flow.confirm(owner, handle=uuid4().hex, confirmed=True, read_current=current)
    with pytest.raises(RefundDenied, match="explicit_click_required"):
        flow.confirm(owner, handle=card.handle, confirmed=1, read_current=current)
    for terms in (
        replace(card.terms, amount=card.terms.amount - 1),
        replace(card.terms, mode="lines", lines=card.lines),
        replace(card.terms, currency="USD"),
    ):
        assert flow.readback(owner, invitation=replace(card, terms=terms)) is None
    assert store.snapshot(card.terms.scope.order).entries == 0


@pytest.mark.parametrize("event", ["close", "new_turn", "read_failure"])
def test_abandoned_or_unverifiable_preview_never_survives(checkout, event):
    store, owner, current, card, flow = checkout
    if event == "close":
        flow.close()
    elif event == "new_turn":
        turn = nominate(flow, owner, current, "不要原路退款，停止办理")
        assert turn.invitation is None
    else:

        def unavailable():
            raise ConnectionError("read failed")

        with pytest.raises(ConnectionError):
            flow.confirm(owner, handle=card.handle, confirmed=True, read_current=unavailable)
    with pytest.raises((RefundDenied, PermissionError)):
        flow.confirm(owner, handle=card.handle, confirmed=True, read_current=current)
    result = RefundHandoff(store, owner).readback(owner, invitation=card)
    assert result.decision_status == "CANCELLED" and result.receipt is None
    assert store.snapshot(card.terms.scope.order).entries == 0


@pytest.mark.parametrize("at", ["after_intent", "after_commit"])
def test_disconnect_only_reconciles_original_card(lab, at):
    connect, owner, terms, current = lab

    def fail(stage):
        if stage == at:
            raise ConnectionError(stage)

    flow = RefundHandoff(connect(fail), owner)
    card = nominate(flow, owner, current).invitation
    with pytest.raises(ConnectionError, match=at):
        flow.confirm(owner, handle=card.handle, confirmed=True, read_current=current)
    recovered = RefundHandoff(connect(), owner)
    expected = "SUCCEEDED" if at == "after_commit" else "UNKNOWN_OUTCOME"
    for _ in range(2):
        assert recovered.readback(owner, invitation=card).execution_status == expected
    with pytest.raises(RefundDenied):
        recovered.confirm(owner, handle=card.handle, confirmed=True, read_current=current)
    assert connect().snapshot(terms.scope.order).entries == int(at == "after_commit")


def test_same_value_line_authority_cannot_be_promoted_to_full_order(lab):
    connect, owner, terms, current = lab
    store = connect()
    owner = replace(owner, approval=uuid4())
    target = replace(terms.scope, approval=str(owner.approval))
    lines = store.snapshot(target.order).lines
    allocated = replace(terms, scope=target, mode="lines", lines=lines)
    store.authorize(RefundGrant(allocated, True, False, "approval_db"), expires_at=200)
    store.set_condition(RefundCondition(target, "received", True, "business_db"))
    flow = RefundHandoff(store, owner)
    with pytest.raises(RefundDenied, match="grant_mismatch"):
        nominate(flow, owner, current)
    assert store.snapshot(target.order).entries == 0
    assert store.snapshot(target.order).approved


def test_close_during_recheck_prevents_dispatch(checkout):
    store, owner, current, card, flow = checkout

    def logout():
        flow.close()
        return current()

    result = flow.confirm(owner, handle=card.handle, confirmed=True, read_current=logout)
    assert result.decision_status == "CANCELLED"
    assert result.execution_status == "NOT_STARTED"
    assert flow.readback(owner, invitation=card) is None
    assert store.snapshot(card.terms.scope.order).entries == 0


def test_second_click_during_recheck_cannot_consume_the_original(checkout):
    store, owner, current, card, flow = checkout

    def overlap():
        with pytest.raises(RuntimeError, match="Concurrent"):
            flow.confirm(owner, handle=card.handle, confirmed=True, read_current=current)
        return current()

    result = flow.confirm(owner, handle=card.handle, confirmed=True, read_current=overlap)
    assert result.execution_status == "SUCCEEDED"
    assert store.snapshot(card.terms.scope.order).entries == 1
