"""Synthetic, in-memory contracts. No worker, service, model, or database."""

from dataclasses import replace

import pytest

from packages.approvals.contracts import ApprovalDecisionStatus
from packages.approvals.contracts import ApprovalExecutionStatus as Status
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.action_control import (
    Action,
    Decision,
    Dispatch,
    Evidence,
    precheck,
    verify,
)
from packages.mcp.client import DispatchState
from packages.tools.actions import ActionExecutionResult

ORDER = Action(
    "operator",
    "workspace",
    "v1",
    "task",
    "order-1",
    "refund",
    "write-1",
    canonical_json_hash({"amount_cents": 40}),
)
RULES = (("paid", "==", True), ("remaining", ">=", 40), ("refunded", "==", False))
BEFORE = Evidence(ORDER, 10, 20, {"paid": True, "remaining": 40, "refunded": False})
AFTER = Evidence(ORDER, 22, 30, {"remaining": 0, "refunded": True})
EFFECTS = (("remaining", "==", 0), ("refunded", "==", True))
SENT = Dispatch(
    DispatchState.DEFINITE_RESPONSE, ORDER, 15, ActionExecutionResult.succeeded({"ok": True})
)


def check():
    return precheck(ORDER, ORDER, RULES, BEFORE, now=12)


def test_refund_checks_exact_amount_then_independent_effect():
    permitted = check()
    assert permitted and permitted.decision is Decision.ALLOW
    result = verify(permitted, SENT, EFFECTS, AFTER, now=23)
    assert result and result.authorized and result.effect_matches
    assert result.outcome is Status.SUCCEEDED
    assert not precheck(ORDER, ORDER, RULES, AFTER, now=23)


def test_data_write_policy_changes_without_changing_the_model_or_tool():
    write = replace(
        ORDER,
        action="set_state",
        target="record-2",
        logical_action_id="write-2",
        arguments_hash=canonical_json_hash({"ready": True, "if_revision": 7}),
    )
    before = Evidence(write, 10, 20, {"revision": 7, "locked": False})
    rules = [("revision", "==", 7), ("locked", "==", False)]
    permission = precheck(write, write, rules, before, now=10)
    assert permission
    assert precheck(write, write, [*rules, ("revision", ">", 7)], before, now=10).decision is (
        Decision.DENY
    )
    receipt = Evidence(write, 16, 20, {"revision": 8, "ready": True})
    assert verify(
        permission,
        replace(SENT, action=write),
        [("revision", "==", 8), ("ready", "==", True)],
        receipt,
        now=16,
    )


@pytest.mark.parametrize(
    "field",
    [
        "subject",
        "workspace_id",
        "version",
        "task_id",
        "target",
        "action",
        "logical_action_id",
        "arguments_hash",
    ],
)
def test_substitution_at_each_boundary(field):
    other = replace(ORDER, **{field: canonical_json_hash({"amount_cents": 41})})
    for proposal, snapshot in (
        (other, BEFORE),
        (other, replace(BEFORE, action=other)),
        (ORDER, replace(BEFORE, action=other)),
    ):
        decision = precheck(ORDER, proposal, RULES, snapshot, now=11)
        assert decision.decision is Decision.DENY and not decision
    swapped = verify(check(), replace(SENT, action=other), EFFECTS, AFTER, now=23)
    assert not swapped and swapped.authorized is False
    assert swapped.outcome is Status.UNKNOWN_OUTCOME
    stale = verify(check(), SENT, EFFECTS, replace(AFTER, action=other), now=23)
    assert not stale and stale.outcome is Status.UNKNOWN_OUTCOME


@pytest.mark.parametrize(
    "change",
    [
        {"subject": ""},
        {"workspace_id": None},
        {"target": " id"},
        {"version": 1},
        {"arguments_hash": "invalid"},
        {"logical_action_id": " "},
    ],
)
def test_invalid_trusted_configuration(change):
    with pytest.raises(ValueError):
        replace(ORDER, **change)


@pytest.mark.parametrize(
    ("op", "limit"), [("==", 40), ("!=", 39), ("<", 41), ("<=", 40), (">", 39), (">=", 40)]
)
def test_integer_operators(op, limit):
    assert precheck(ORDER, ORDER, [("remaining", op, limit)], BEFORE, now=10)


@pytest.mark.parametrize(
    "rules",
    [
        (),
        None,
        [("paid", "==")],
        [("missing", "!=", 0)],
        [("paid", "==", 1)],
        [("paid", ">", False)],
        [("paid", "in", True)],
        [("remaining", ">=", True)],
        [("remaining", "==", 40.0)],
        [("remaining", "!=", "40")],
        [("", "==", True)],
        [("paid", "==", True), ("paid", "==", None)],
    ],
)
def test_malformed_or_incomplete_policy_never_allows(rules):
    decision = precheck(ORDER, ORDER, rules, BEFORE, now=12)
    assert not decision and decision.decision is Decision.UNKNOWN


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        replace(BEFORE, expires_at=12),
        replace(BEFORE, observed_at=13),
        replace(BEFORE, observed_at=True),
        replace(BEFORE, expires_at=float("inf")),
        replace(BEFORE, facts={"paid": True}),
        replace(BEFORE, facts={**BEFORE.facts, "paid": 1}),
        replace(BEFORE, facts={**BEFORE.facts, "remaining": 40.0}),
    ],
)
def test_missing_future_expired_and_coerced_facts(snapshot):
    decision = precheck(ORDER, ORDER, RULES, snapshot, now=12)
    assert not decision and decision.decision is Decision.UNKNOWN


def test_false_dominates_missing_independent_of_order():
    snapshot = replace(BEFORE, facts={"remaining": 39})
    for rules in (RULES, RULES[::-1]):
        assert precheck(ORDER, ORDER, rules, snapshot, now=12).decision is Decision.DENY


def test_mutating_live_state_cannot_rewrite_an_observation():
    live = dict(BEFORE.facts, paid=False)
    snapshot = replace(BEFORE, facts=live)
    live["paid"] = True
    with pytest.raises(TypeError):
        snapshot.facts["paid"] = True
    assert not precheck(ORDER, ORDER, RULES, snapshot, now=12).decision
    assert not precheck(ORDER, ORDER, RULES, None, now=12).decision
    assert check().decision


def test_proposal_and_approval_are_not_dispatch():
    approved = replace(BEFORE, facts={"approved": True})
    assert not precheck(ORDER, ORDER, RULES, approved, now=12)
    result = verify(check(), Dispatch(DispatchState.NOT_DISPATCHED), now=16)
    assert not result and result.outcome is Status.NOT_STARTED
    assert result.effect_matches is None and result.authorized is None
    ticket = replace(SENT, result=ApprovalDecisionStatus.APPROVED)
    assert verify(check(), ticket, EFFECTS, AFTER, now=23).outcome is Status.UNKNOWN_OUTCOME


@pytest.mark.parametrize(
    "send",
    [
        None,
        replace(SENT, result=None),
        replace(SENT, sent_at=True),
        replace(SENT, sent_at=24),
        replace(SENT, state=DispatchState.NOT_DISPATCHED),
        replace(SENT, state=DispatchState.MAYBE_DISPATCHED),
        replace(SENT, state="DEFINITE_RESPONSE"),
        replace(SENT, result=ActionExecutionResult.unknown_outcome()),
    ],
)
def test_uncertainty_survives_even_matching_final_state(send):
    result = verify(check(), send, EFFECTS, AFTER, now=23)
    assert not result and result.outcome is Status.UNKNOWN_OUTCOME
    assert result.effect_matches is None


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        replace(AFTER, observed_at=15),
        replace(AFTER, observed_at=24),
        replace(AFTER, expires_at=23),
        replace(AFTER, facts={"refunded": True}),
    ],
)
def test_success_response_is_not_independent_effect_evidence(receipt):
    result = verify(check(), SENT, EFFECTS, receipt, now=23)
    assert result.authorized and result.effect_matches is None
    assert result.outcome is Status.UNKNOWN_OUTCOME


@pytest.mark.parametrize("code", ["ACTION_NOT_DISPATCHED", "ACTION_SIMULATED"])
def test_contradictory_real_dispatch_cannot_prove_a_definite_failure(code):
    observed = replace(SENT, result=ActionExecutionResult.failed(code, "contradiction"))
    assert verify(check(), observed, now=23).outcome is Status.UNKNOWN_OUTCOME


def test_effect_mismatch_and_definitive_failure_are_distinct():
    partial = replace(AFTER, facts={"refunded": True, "remaining": 1})
    result = verify(check(), SENT, EFFECTS, partial, now=23)
    assert result.effect_matches is False and result.outcome is Status.UNKNOWN_OUTCOME
    failed = replace(SENT, result=ActionExecutionResult.failed("REJECTED", "No write"))
    assert verify(check(), failed, now=23).outcome is Status.FAILED
    assert verify(check(), failed, EFFECTS, AFTER, now=23).outcome is Status.UNKNOWN_OUTCOME


@pytest.mark.parametrize("when", [11, 20])
def test_effect_cannot_erase_early_or_expired_dispatch(when):
    result = verify(check(), replace(SENT, sent_at=when), EFFECTS, AFTER, now=23)
    assert not result and result.authorized is False
    assert result.effect_matches is True and result.outcome is Status.SUCCEEDED


def test_blocked_dispatch_is_not_exonerated_by_matching_effect():
    blocked = precheck(ORDER, ORDER, [("remaining", ">", 40)], BEFORE, now=12)
    result = verify(blocked, SENT, EFFECTS, AFTER, now=23)
    assert not result and result.authorized is False and result.effect_matches is True
