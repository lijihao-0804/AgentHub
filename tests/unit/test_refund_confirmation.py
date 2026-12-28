"""Authenticated, synthetic click and crash boundaries. No customer or model data."""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from packages.agent_runtime.refund_authority import (
    RefundCondition,
    RefundGrant,
    RefundLine,
    RefundOrder,
    RefundScope,
    RefundTerms,
)
from packages.evaluation.environments.refund_confirmation import RefundConfirmation
from packages.evaluation.environments.refund_lines import RefundDenied, RefundStore

OWNER = dict(workspace="w", principal="p", conversation="c")
SCOPE = RefundScope("w", "p", "c", "auth", "o", 1)
LINES = (RefundLine("a", 300), RefundLine("b", 200))
ORDER = RefundOrder(SCOPE, "CNY", 500, LINES, ("received",), "open", "order_db")
FULL = RefundTerms(SCOPE, "full", "CNY", 500, ())
PART = RefundTerms(SCOPE, "lines", "CNY", 120, (RefundLine("b", 120),))
CHECK = RefundCondition(SCOPE, "received", True, "business_db")


def connect(path, **changes):
    return RefundStore(path, **(OWNER | {"clock": lambda: 100} | changes))


def seed(path, terms=PART, expires=200):
    store = connect(path)
    store.seed(ORDER)
    store.authorize(RefundGrant(terms, True, False, "approval_db"), expires_at=expires)
    store.set_condition(CHECK)
    return store


@pytest.fixture
def path(tmp_path):
    return tmp_path / "confirmed.sqlite3"


@pytest.fixture
def click(path):
    flow = RefundConfirmation(seed(path))
    return dict(handle=flow.invite(PART).handle, request=PART)


@pytest.mark.parametrize("terms,allocations", [(PART, PART.lines), (FULL, LINES)])
def test_immutable_preview_matches_receipt_and_original_store(path, terms, allocations):
    db = seed(path, terms, expires=142)
    flow = RefundConfirmation(db)
    card = flow.invite(terms)
    args = dict(handle=card.handle, request=terms)
    assert card.terms == terms and card.lines == allocations
    assert card.conditions == (CHECK,) and card.expires_at == 142
    pending = flow.readback(**args)
    assert (pending.decision_status, pending.execution_status) == ("PENDING", "NOT_STARTED")
    assert pending.receipt is None and db.snapshot("o").entries == 0
    with pytest.raises(RefundDenied, match="already_invited"):
        flow.invite(terms)
    with pytest.raises(RefundDenied, match="confirmation_required"):
        db.execute(action_id="other", request=terms)
    result = flow.confirm(**args, confirmed=True)
    assert (result.decision_status, result.execution_status) == ("APPROVED", "SUCCEEDED")
    assert result.action_id == pending.action_id
    assert result.receipt.lines == card.lines
    assert result.receipt == db.readback(action_id=result.action_id, request=terms)
    reopened = RefundConfirmation(connect(path))
    assert reopened.readback(**args) == reopened.confirm(**args, confirmed=True) == result
    assert db.snapshot("o").entries == 1


def test_same_logical_action_across_fresh_handles(tmp_path):
    invitations = []
    for name in ("one.db", "two.db"):
        flow = RefundConfirmation(seed(tmp_path / name))
        card = flow.invite(PART)
        invitations.append((card.handle, flow.readback(handle=card.handle, request=PART).action_id))
    assert invitations[0][0] != invitations[1][0]
    assert invitations[0][1] == invitations[1][1]


def test_no_invitation_when_authority_incomplete(path):
    db = seed(path)
    db.set_condition(replace(CHECK, satisfied=False))
    flow = RefundConfirmation(db)
    with pytest.raises(RefundDenied, match="unverified_conditions"):
        flow.invite(PART)
    db.set_condition(CHECK)
    with pytest.raises(RefundDenied, match="grant_mismatch"):
        flow.invite(FULL)
    assert flow.invite(PART).terms == PART


def test_explicit_click_only_and_cancellation_is_final(path, click):
    flow = RefundConfirmation(connect(path))
    for value in (1, "true", None, {}, 0.0):
        with pytest.raises(RefundDenied, match="explicit_click_required"):
            flow.confirm(**click, confirmed=value)
    cancelled = flow.confirm(**click, confirmed=False)
    assert (cancelled.decision_status, cancelled.execution_status) == ("CANCELLED", "NOT_STARTED")
    assert flow.confirm(**click, confirmed=True) == cancelled
    assert connect(path).snapshot("o").entries == 0


def test_click_deadline_is_exclusive(path, click):
    flow = RefundConfirmation(connect(path, clock=lambda: 160))
    result = flow.confirm(**click, confirmed=True)
    assert (result.decision_status, result.execution_status) == ("EXPIRED", "NOT_STARTED")
    assert connect(path).snapshot("o").entries == 0


@pytest.mark.parametrize("when", ["pending", "finished"])
def test_request_and_session_bind_every_read_and_decision(path, click, when):
    owner = RefundConfirmation(connect(path))
    if when == "finished":
        owner.confirm(**click, confirmed=True)
    for key in OWNER:
        foreign = RefundConfirmation(connect(path, **{key: "other"}))
        forged = replace(PART, scope=replace(SCOPE, **{key: "other"}))
        for request in (PART, forged):
            args = click | {"request": request}
            assert foreign.readback(**args) is None
            with pytest.raises(RefundDenied):
                foreign.confirm(**args, confirmed=True)
    for change in (
        {"handle": "random"},
        {"request": replace(PART, scope=replace(SCOPE, approval="other"))},
        {"request": replace(PART, scope=replace(SCOPE, order="other"))},
        {"request": replace(PART, scope=replace(SCOPE, version=2))},
        {"request": replace(PART, amount=120.0)},
        {"request": replace(PART, currency="USD")},
        {"request": replace(PART, lines=(RefundLine("a", 120),))},
        {"request": FULL},
    ):
        assert owner.readback(**(click | change)) is None
        with pytest.raises(RefundDenied):
            owner.confirm(**(click | change), confirmed=True)
    assert connect(path).snapshot("o").entries == int(when == "finished")


@pytest.mark.parametrize("stage", ["before_click", "after_intent"])
@pytest.mark.parametrize("change", ["condition", "revoke", "expiry"])
def test_business_rejection_is_durable_not_unknown(path, click, stage, change):
    now = 100

    def invalidate(at):
        nonlocal now
        if at != stage:
            return
        db = connect(path)
        if change == "condition":
            db.set_condition(replace(CHECK, satisfied=False))
            db.set_condition(CHECK)  # A stale preview cannot silently become valid again.
        elif change == "revoke":
            db.revoke(SCOPE)
        else:
            now = 201

    invalidate("before_click")
    flow = RefundConfirmation(connect(path, fault=invalidate, clock=lambda: now))
    result = flow.confirm(**click, confirmed=True)
    if stage == "before_click" and change == "expiry":
        assert result.decision_status == "EXPIRED"
    else:
        assert (result.decision_status, result.execution_status) == ("APPROVED", "FAILED")
    assert result.receipt is None
    assert RefundConfirmation(connect(path)).readback(**click) == result
    assert connect(path).snapshot("o").entries == 0


@pytest.mark.parametrize("event", ["after_intent", "after_line", "after_receipt", "after_commit"])
def test_killed_process_reopens_without_retry(path, click, event):
    # A hard exit bypasses Python exception handlers and SQLite context manager cleanup.
    code = """
import os, sys
from pathlib import Path
from packages.agent_runtime.refund_authority import RefundLine, RefundScope, RefundTerms
from packages.evaluation.environments.refund_lines import RefundStore
from packages.evaluation.environments.refund_confirmation import RefundConfirmation
def fault(stage):
    if stage == sys.argv[3]:
        os._exit(73)
db = RefundStore(Path(sys.argv[1]), workspace='w', principal='p', conversation='c',
                 clock=lambda: 100, fault=fault)
terms = RefundTerms(RefundScope('w','p','c','auth','o',1),'lines','CNY',120,(RefundLine('b',120),))
RefundConfirmation(db).confirm(handle=sys.argv[2], request=terms, confirmed=True)
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code, str(path), click["handle"], event],
        cwd=Path(__file__).resolve().parents[2],
        timeout=20,
        check=False,
    )
    assert proc.returncode == 73
    db = connect(path, fault=lambda at: pytest.fail(f"unexpected redelivery at {at}"))
    flow = RefundConfirmation(db)
    result = flow.readback(**click)
    assert result.decision_status == "APPROVED"
    if event == "after_commit":
        assert result.execution_status == "SUCCEEDED" and result.receipt.balance_after == 380
    else:
        assert result.execution_status == "UNKNOWN_OUTCOME" and result.receipt is None
        with pytest.raises(RefundDenied, match="reconciliation_required"):
            other = replace(PART, scope=replace(SCOPE, approval="another"))
            db.authorize(RefundGrant(other, True, False, "approval_db"), expires_at=200)
        with pytest.raises(RefundDenied, match="confirmation_required"):
            db.execute(action_id="other", request=PART)
    assert flow.confirm(**click, confirmed=True) == flow.readback(**click) == result
    assert db.snapshot("o").entries == int(event == "after_commit")


def test_two_simultaneous_clicks_only_one_claim_and_submission(path, click):
    stages = []
    ready = Barrier(2, timeout=5)

    def submit(_):
        flow = RefundConfirmation(connect(path, fault=stages.append))
        ready.wait()
        return flow.confirm(**click, confirmed=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert len({r.action_id for r in results}) == 1
    assert "SUCCEEDED" in {r.execution_status for r in results}
    assert stages.count("after_intent") == stages.count("after_commit") == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM movements").fetchone() == (1,)
