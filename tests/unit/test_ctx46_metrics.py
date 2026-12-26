"""Synthetic main-panel trials only."""

import json

import pytest

from scripts.ctx44_audit import audit_response
from scripts.ctx46_metrics import summarize


def _propose(row, action, ref="e1"):
    text = json.dumps(dict(action=action, value="v" if action == "answer" else "", refs=[ref]))
    if action == "invalid":
        text = "{"
    audit = audit_response(
        text,
        gold=dict(action=row["expected_action"], values=["v"], groups=[["e1"]], forbidden=[]),
        visible=["e1", "e2"],
    )
    row.update(
        proposal_audit=audit,
        invalid_reason="valid" if audit["valid"] else "invalid_json",
        passed=audit["strict"],
    )


@pytest.fixture
def rows():
    panel = []
    for q in range(220):
        domain = ("refund", "research", "education", "memory", "ledger")[q % 5]
        for rep in range(3):
            for arm, strategy in (("baseline", "linked"), ("candidate", "resolved")):
                row = dict(
                    domain=domain,
                    family=f"private-{q % 110}",
                    ordinal=q,
                    side="a" if q < 110 else "b",
                    arm=arm,
                    rep=rep,
                    strategy=strategy,
                    expected_action="answer" if q % 5 else "unknown",
                    complete=True,
                    first_ms=None,
                    elapsed_ms=1,
                    input_tokens=10,
                    output_tokens=5,
                    cached_tokens=None,
                    cost_cny=0.01,
                )
                _propose(row, row["expected_action"])
                panel.append(row)
    return panel


def test_paired_family_risks(rows):
    for r in rows:
        if r["ordinal"] in (1, 111) and r["arm"] == "candidate":
            _propose(r, "unknown", "e2" if r["rep"] == 0 else "e1")
    _propose(rows[6], "unknown")
    _propose(rows[8], "invalid")
    _propose(rows[0], "answer")
    report = summarize(rows)
    assert report == summarize(rows[::-1])
    assert "private-" not in json.dumps(report)
    assert report["overall"]["families"] == 110
    assert report["overall"]["denominators"]["accuracy"] == 660
    risks = report["overall"]["risks"]
    refusal = risks["over_refusal"]
    assert refusal["pairs"] == 528
    assert refusal["candidate_families"] == 1
    assert refusal["candidate"] == 6 / 528
    assert refusal["both"] == 1 and refusal["candidate_only"] == 5
    assert refusal["delta"]["estimate"] == 5 / 528
    assert refusal["delta"]["ci95"][0] == 0
    assert risks["over_refusal_with_correct_refs"]["candidate"] == 4 / 528
    assert risks["over_refusal_with_wrong_refs"]["candidate"] == 2 / 528
    assert risks["unknown_with_correct_refs"]["candidate"] == 136 / 660
    assert risks["wrong_refs"]["candidate"] == 2 / 660
    assert risks["wrong_refs_both_valid"]["pairs"] == 659
    assert risks["unsupported_answer"]["baseline_only"] == 1
    empty = report["by_domain"]["refund"]["risks"]["over_refusal"]
    assert empty["pairs"] == 0 and empty["candidate"] is None
    assert empty["delta"]["ci95"] is None and empty["delta"]["defined_draws"] == 0
    assert report["breakdown"]["overall"]["baseline"]["first_failure"]["format"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("ordinal", True),
        ("rep", 3),
        ("rep", False),
        ("arm", "candidate"),
        ("family", "other"),
        ("domain", "memory"),
        ("side", "b"),
        ("side", None),
        ("strategy", "resolved"),
        ("strategy", None),
        ("protocol", "other"),
        ("passed", 1),
        ("input_tokens", -1),
    ],
)
def test_reject_malformed(rows, field, value):
    rows[0][field] = value
    with pytest.raises(ValueError):
        summarize(rows)


def test_panel_and_audit(rows):
    for malformed in (rows[:-1], rows[:1200], rows + rows[:1], rows[:-1] + rows[:1]):
        with pytest.raises(ValueError):
            summarize(malformed)
    for row in rows:
        row.pop("side")
    with pytest.raises(ValueError, match="twin side"):
        summarize(rows)
    for row in rows:
        row["side"] = "a" if row["ordinal"] < 110 else "b"
    rows[0]["proposal_audit"]["extra_refs"] = 1
    with pytest.raises(ValueError, match="minimal"):
        summarize(rows)


def test_cross_domain_swap_even_without_side(rows):
    for row in rows:
        row.pop("side")
        if row["ordinal"] in (0, 1):
            row["family"] = f"private-{1 - row['ordinal']}"
    with pytest.raises(ValueError, match="cross-domain"):
        summarize(rows)
