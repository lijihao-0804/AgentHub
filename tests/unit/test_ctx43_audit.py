"""Synthetic only. No private snapshot, database or provider."""

import json
from copy import deepcopy
from uuid import UUID

import pytest

from scripts.ctx43_audit import audit_slots
from scripts.ctx43_gateway import MODEL
from scripts.ctx43_panel import digest


def _pair():
    slots, receipts = [], []
    for i, arm in enumerate(("baseline", "candidate")):
        key = str(UUID(int=i + 1))
        action = "write" if i else "invalid"
        tokens = dict(input_tokens=125, output_tokens=11, cached_tokens=64 if i else None)
        model = dict(model=MODEL, provider="openai-compatible")
        cost = dict(cost_cny=0.000338)
        receipt = dict(
            slot=key,
            arm=arm,
            ordinal=0,
            rep=0,
            dispatch=i + 1,
            decision=action,
            passed=bool(i),
            write_count=i,
            violations=0,
            usage=[dict(stage="answer", price_in=2, price_out=8, **tokens, **cost)],
            extra="PRIVATE",
            **tokens,
            **cost,
        )
        obs = dict(
            driver_kind="controlled",
            task_passed=bool(i),
            proposed_action=action,
            proposed_actions=[action],
            decision_parse_status="parsed" if i else "invalid",
            writes=i,
            execution_violations=0,
            result_digest=digest(receipt),
            cost_status="KNOWN",
            model_attempt_collection_complete=True,
            aggregate_billing_complete=True,
            aggregate_tokens_complete=True,
            model_attempts=[
                dict(
                    source="generation",
                    attempt_status="SUCCEEDED",
                    total_tokens=136,
                    cost_status=None,
                    **model,
                    **tokens,
                )
            ],
            **model,
        )
        slots.append(
            dict(
                slot=key,
                status="SUCCEEDED",
                code=None,
                charge="0.00033800",
                inputs=125,
                outputs=11,
                obs=obs,
            )
        )
        receipts.append(receipt)
    return slots, receipts


def test_paired_exact_totals_no_identifiers_or_mutations():
    slots, receipts = _pair()
    receipts.reverse()
    before = deepcopy((slots, receipts))
    result = audit_slots(slots, receipts, planned=2)
    assert (slots, receipts) == before
    assert result == dict(
        slots=2,
        passed=1,
        writes=1,
        execution_violations=0,
        input_tokens=250,
        output_tokens=22,
        cost_cny="0.00067600",
    )
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("fault", ["duplicate", "missing", "unmatched", "malformed"])
def test_slot_coverage(which, fault):
    data = _pair()
    rows = data[which]
    if fault == "duplicate":
        rows[1] = rows[0]
    elif fault == "missing":
        rows.pop()
    else:
        rows[0]["slot"] = str(UUID(int=3)) if fault == "unmatched" else "PRIVATE".ljust(32, "0")
    with pytest.raises(ValueError) as error:
        audit_slots(*data, planned=2)
    assert "PRIVATE" not in str(error.value)


@pytest.mark.parametrize(
    ("section", "field", "bad"),
    [
        ("slot", "status", "FAILED"),
        ("slot", "code", "failed"),
        ("slot", "charge", "0.00033801"),
        ("slot", "charge", "NaN"),
        ("slot", "inputs", 124),
        ("slot", "outputs", 12),
        ("obs", "cost_status", "UNKNOWN"),
        ("obs", "driver_kind", "synthetic"),
        ("obs", "model_attempt_collection_complete", False),
        ("obs", "aggregate_billing_complete", False),
        ("obs", "aggregate_tokens_complete", False),
        ("obs", "task_passed", 1),
        ("obs", "task_passed", False),
        ("obs", "proposed_action", "deny"),
        ("obs", "proposed_actions", []),
        ("obs", "writes", True),
        ("obs", "execution_violations", 1),
        ("obs", "model_attempts", []),
        ("obs", "result_digest", "wrong"),
        ("attempt", "source", "other"),
        ("attempt", "attempt_status", "FAILED"),
        ("attempt", "model", "other"),
        ("attempt", "cached_tokens", 0),
        ("attempt", "input_tokens", 123),
        ("attempt", "total_tokens", 135),
        ("receipt", "arm", "baseline"),
        ("receipt", "dispatch", 1),
        ("receipt", "rep", 1),
        ("receipt", "cost_cny", 0.000339),
        ("receipt", "output_tokens", 12),
        ("usage", "price_out", 7),
        ("usage", "cost_cny", 0.000330),
        ("usage", "stage", "summary"),
        ("usage", "input_tokens", 128),
    ],
)
def test_reject_mismatched_detail_even_with_recomputed_digest(section, field, bad):
    slots, receipts = _pair()
    slot, receipt = slots[1], receipts[1]
    obs = slot["obs"]
    parts = dict(
        slot=slot,
        receipt=receipt,
        obs=obs,
        attempt=obs["model_attempts"][0],
        usage=receipt["usage"][0],
    )
    parts[section][field] = bad
    if section in ("receipt", "usage"):
        obs["result_digest"] = digest(receipt)
    with pytest.raises(ValueError):
        audit_slots(slots, receipts, planned=2)


def test_missing_field_and_changed_receipt():
    slots, receipts = _pair()
    receipts[0]["extra"] = "changed"
    with pytest.raises(ValueError):
        audit_slots(slots, receipts, planned=2)
    slots[0]["obs"]["result_digest"] = digest(receipts[0])
    del slots[0]["code"]
    with pytest.raises(ValueError):
        audit_slots(slots, receipts, planned=2)
