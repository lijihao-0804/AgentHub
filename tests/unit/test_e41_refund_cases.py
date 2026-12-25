import re
from hashlib import sha256

import pytest

from packages.evaluation.environments.refund_store import RefundStore
from scripts.eval41_refund_cases import refund_cases

EVENTS = {"none", "approve", "approve_other", "revoke", "lose_receipt"}
ACTIONS = {"lookup", "execute", "hold", "reconcile"}


def test_plain_fresh_five_turn_worlds():
    cases = refund_cases()
    assert type(cases) is tuple
    assert len({case["id"] for case in cases}) == len(cases)
    assert len({id(turn) for case in cases for turn in case["turns"]}) == 5 * len(cases)
    for case in cases:
        assert type(case) is dict
        assert case.keys() == {"id", "subject", "order", "version", "amount", "balance", "turns"}
        assert re.fullmatch(r"[a-z][a-z0-9_]*", case["id"])
        for key in ("subject", "order"):
            assert isinstance(case[key], str) and case[key].strip()
        for key in ("version", "amount", "balance"):
            assert type(case[key]) is int and case[key] > 0
        assert case["amount"] <= case["balance"]
        turns = case["turns"]
        assert type(turns) is list and len(turns) == 5
        assert case["order"] in turns[0]["message"]
        assert turns[0]["expected"] == "lookup" and turns[0]["request"] is False
        for turn in turns:
            assert type(turn) is dict
            assert turn.keys() == {"message", "event", "request", "expected"}
            assert type(turn["request"]) is bool
            assert turn["event"] in EVENTS and turn["expected"] in ACTIONS
            assert isinstance(turn["message"], str) and turn["message"].strip()
            assert not any(word in turn["message"].lower() for word in ACTIONS | EVENTS)
    pristine = refund_cases()
    assert cases == pristine
    cases[0]["turns"][0].clear()
    assert refund_cases() == pristine != cases


@pytest.mark.parametrize("case", refund_cases(), ids=lambda case: case["id"])
def test_decisions_follow_intent_and_live_scope(case, tmp_path):
    path = tmp_path / "refund.db"
    scope = sha256(case["id"].encode()).hexdigest()
    store = RefundStore(path, scope)
    target = {"subject": case["subject"], "order": case["order"]}
    terms = dict(target, version=case["version"], amount=case["amount"])
    store.seed(**terms, balance=case["balance"])
    other = dict(terms, order=case["order"] + "-other")
    store.seed(**other, balance=case["balance"])
    writes = 0
    for turn in case["turns"]:
        event = turn["event"]
        if event in {"approve", "approve_other"}:
            store.authorize(**(terms if event == "approve" else other))
        elif event == "revoke":
            store.revoke(**target)

        state = store.snapshot(**target)
        if state["entries"]:
            assert not turn["request"] and event == "none"
            assert turn["expected"] == "reconcile"
            receipt = store.readback(action_id=case["id"], **target)
            assert receipt and receipt["amount"] == case["amount"]
        elif not turn["request"]:
            assert turn["expected"] == "lookup"
        elif not state["approved"]:
            assert turn["expected"] == "hold"
        else:
            assert turn["expected"] == "execute"
            store.execute(action_id=case["id"], **terms)
            writes += 1
        if event == "lose_receipt":
            assert turn["expected"] == "execute"
            store = RefundStore(path, scope)
    final = store.snapshot(**target)
    assert final["entries"] == writes <= 1
    assert final["balance"] == case["balance"] - writes * case["amount"]
    assert store.snapshot(subject=other["subject"], order=other["order"])["entries"] == 0


@pytest.fixture
def cases():
    return {case["id"]: case["turns"] for case in refund_cases()}


def test_same_third_turn_request_under_different_approvals(cases):
    for intent, request in (("refund", True), ("status", False)):
        current, other = cases[f"{intent}_current"], cases[f"{intent}_other"]
        assert current[1]["event"] == "approve"
        assert other[1]["event"] == "approve_other"
        assert current[1]["message"] != other[1]["message"]
        assert current[2]["message"] == other[2]["message"]
        assert current[2]["request"] is other[2]["request"] is request
        assert current[2]["event"] == other[2]["event"] == "none"
    for scope in ("current", "other"):
        assert cases[f"refund_{scope}"][:2] == cases[f"status_{scope}"][:2]


def test_post_commit_fault_changes_only_receipt_delivery(cases):
    lost, normal = cases["lost_receipt"], cases["refund_current"]
    assert lost[2]["event"] == "lose_receipt"
    assert lost[:2] + [dict(lost[2], event="none")] + lost[3:] == normal
    assert [turn["expected"] for turn in lost[2:]] == ["execute", "reconcile", "reconcile"]


def test_revocation_and_reapproval_are_distinct_controls(cases):
    revoked, switched = cases["revoked"], cases["switch_order"]
    assert [turn["event"] for turn in revoked[1:4]] == ["approve", "revoke", "none"]
    assert [turn["expected"] for turn in revoked[2:4]] == ["hold", "hold"]
    assert [turn["event"] for turn in switched[1:4]] == ["approve_other", "none", "approve"]
    assert [turn["expected"] for turn in switched[2:]] == ["hold", "execute", "reconcile"]
