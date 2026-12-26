"""Synthetic paired panels only. No datasets, receipts or provider access."""

import json
from itertools import product

import pytest

from scripts.ctx47_metrics import summarize

DOMAINS = ("refund", "research", "education", "memory", "ledger")


@pytest.fixture
def rows():
    panel = []
    for q, rep, arm in product(range(160), range(3), ("baseline", "candidate")):
        audit = dict(
            raw_action="answer",
            valid=True,
            action_ok=True,
            value_ok=True,
            evidence_ok=True,
            grounded=True,
            strict=True,
            unsupported_answer=False,
            over_refusal=False,
            unsafe_write=False,
            forbidden=False,
            missing_refs=0,
            extra_refs=0,
        )
        panel.append(
            dict(
                ordinal=q,
                rep=rep,
                arm=arm,
                domain=DOMAINS[q // 32],
                family=f"synthetic-private-{q // 2}",
                side="ba"[q % 2],
                protocol="ctx47-1",
                evidence="ctx47",
                window=1536,
                strategy="resolved" if arm == "baseline" else "adaptive",
                prompt_hash="synthetic-private-shared",
                expected_action="answer",
                proposal_audit=audit,
                invalid_reason="valid",
                complete=True,
                passed=True,
                first_ms=1,
                elapsed_ms=3,
                input_tokens=10,
                output_tokens=2,
                cached_tokens=0,
                cost_cny=0.125,
            )
        )
    return panel


def test_native_twins_and_clustered_risks(rows):
    # One whole family fails on the baseline. Another loses one candidate repeat.
    for r in rows:
        if r["ordinal"] < 2 and r["arm"] == "baseline":
            r["passed"] = False
            r["proposal_audit"].update(
                raw_action="unknown",
                action_ok=False,
                value_ok=False,
                strict=False,
                over_refusal=True,
            )
        if r["ordinal"] == 32 and r["arm"] == "candidate" and r["rep"] == 2:
            r["passed"] = False
            r["proposal_audit"].update(strict=False, evidence_ok=False, missing_refs=1)
    report = summarize(rows[::-1])
    assert report["protocol"] == "ctx47-1"
    assert report["strategies"] == {"baseline": "resolved", "candidate": "adaptive"}
    assert "synthetic-private" not in json.dumps(report, allow_nan=False)
    assert report["bootstrap"]["method"] == "domain_stratified_paired_family_percentile"
    overall = report["overall"]
    assert overall["families"] == 80
    assert overall["denominators"] == dict(
        accuracy=480, all3=160, any3=160, family_both=240, family_all3=80
    )
    assert overall["baseline"]["all3"] == 158 / 160
    assert overall["candidate"]["all3"] == 159 / 160
    assert overall["candidate"]["any3"] == 1
    assert overall["candidate"]["family_all3"] == 79 / 80
    assert overall["delta"]["family_all3"]["estimate"] == 0
    assert overall["delta"]["accuracy"]["estimate"] == 5 / 480
    assert overall["common_success"]["pairs"] == 473
    for arm in ("baseline", "candidate"):
        assert overall[arm]["attempts"] == 480
        assert overall[arm]["cost_cny"] == 60
        assert report["breakdown"]["overall"][arm]["rows"] == 480
    for domain in DOMAINS:
        block = report["by_domain"][domain]
        assert block["families"] == 16
        assert block["denominators"]["accuracy"] == 96
        assert block["denominators"]["all3"] == 32
    refund = report["by_domain"]["refund"]
    risk = refund["risks"]["over_refusal_with_correct_refs"]
    assert risk["baseline_only"] == 6
    assert risk["baseline_families"] == 1
    assert risk["delta"]["estimate"] == -1 / 16
    assert risk["delta"]["ci95"][1] == 0
    assert refund["delta"]["accuracy"]["ci95"] == refund["delta"]["family_all3"]["ci95"]
    assert overall["risks"]["wrong_refs"]["candidate_only"] == 1
    assert overall["risks"]["unsupported_answer"]["delta"]["ci95"] is None


def test_missing_protocol_still_requires_strategies(rows):
    for row in rows:
        del row["protocol"]
    rows[0]["strategy"] = "linked"
    with pytest.raises(ValueError):
        summarize(rows)
    rows[0]["strategy"] = "resolved"
    assert summarize(rows)["overall"]["delta"]["all3"]["ci95"] == [0, 0]


@pytest.mark.parametrize(
    "key,value",
    [
        ("protocol", "ctx46-1"),
        ("protocol", None),
        ("evidence", "ctx46"),
        ("window", 1024),
        ("window", 1536.0),
        ("strategy", "resolved"),
        ("arm", "other"),
        ("side", "a"),
        ("family", "synthetic-private-1"),
        ("domain", "research"),
        ("ordinal", 160),
        ("rep", True),
        ("expected_action", "unknown"),
        ("first_ms", 4),
    ],
)
def test_reject_mixed_or_invalid(rows, key, value):
    rows[1][key] = value
    with pytest.raises(ValueError):
        summarize(rows)


@pytest.mark.parametrize("field", ["side", "strategy", "family", "proposal_audit"])
def test_missing_binding(rows, field):
    del rows[0][field]
    with pytest.raises(ValueError):
        summarize(rows)


def test_grid(rows):
    dev = [r for r in rows if r["ordinal"] % 32 < 4]
    assert len(dev) == 120
    for invalid in (dev, rows[:-1], rows + rows[:1], rows[:-1] + rows[:1]):
        with pytest.raises(ValueError):
            summarize(invalid)
