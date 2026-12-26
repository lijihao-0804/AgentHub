"""Fabricated DEV grids only. No datasets or transport."""

import pytest

from scripts import ctx44_pairing as pairing
from scripts import ctx45_breakdown as breakdown


def grid(n=16):
    proposal = dict(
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
        raw_action="answer",
    )
    domains = ("refund", "research", "education", "memory", "ledger")
    return [
        dict(
            ordinal=q,
            family=f"f{q // 2}",
            domain=domains[q // (2 * n)],
            side="a" if q % 2 else "b",
            arm=arm,
            strategy=strategy,
            rep=rep,
            passed=True,
            complete=True,
            expected_action="answer",
            invalid_reason="valid",
            proposal_audit=proposal.copy(),
            elapsed_ms=10,
            first_ms=2,
            cost_cny=0.1,
            input_tokens=15,
            output_tokens=8,
            cached_tokens=0,
        )
        for q in range(10 * n)
        for rep in range(3)
        for arm, strategy in (("baseline", "resolved"), ("candidate", "adaptive"))
    ]


def test_native(monkeypatch):
    real = pairing.paired
    rows = grid()[::-1]

    def capture(outcomes):
        assert [r["side"] for r in outcomes[:12]] == ["b"] * 6 + ["a"] * 6
        return real(outcomes)

    monkeypatch.setattr(pairing, "paired", capture)
    result = pairing.summarize(rows, families_per_domain=16)
    assert result["overall"]["common_success"]["pairs"] == 480
    assert len(result["by_domain"]) == 5
    for row in rows:
        del row["cost_cny"]
    audit = breakdown.summarize(rows, families_per_domain=16)
    for arm in ("baseline", "candidate"):
        assert audit["overall"][arm]["first_failure"]["pass"] == 480
        assert audit["by_domain"]["memory"][arm]["rows"] == 96


@pytest.mark.parametrize("module", [pairing, breakdown])
@pytest.mark.parametrize(
    "change",
    [
        {"side": "a"},
        {"side": "A"},
        {"side": None},
        {"strategy": "adaptive"},
        {"strategy": "legacy"},
        {"arm": "resolved"},
        {"rep": True},
        {"family": "other"},
        {"ordinal": 1},
        {"domain": "other"},
        {},
    ],
)
def test_bad_twin(module, change):
    rows = grid()
    if change:
        rows[0].update(change)
    else:
        for row in rows:
            del row["side"]
    with pytest.raises(ValueError):
        module.summarize(rows, families_per_domain=16)


@pytest.mark.parametrize("module", [pairing, breakdown])
def test_opt_in(module):
    rows = grid()
    with pytest.raises(ValueError):
        module.summarize(rows)
    for n in (16.0, True, 15, 20, 22):
        with pytest.raises(ValueError):
            module.summarize(rows, families_per_domain=n)
    with pytest.raises(ValueError):
        module.summarize(rows[:-1], families_per_domain=16)


def test_legacy():
    for n in (2, 20, 22):
        rows = grid(n)
        for row in rows:
            del row["side"]
            del row["strategy"]
        assert breakdown.summarize(rows)["overall"]["baseline"]["rows"] == n * 30
        if n == 22:
            rows[0]["side"] = "a"
            with pytest.raises(ValueError):
                breakdown.summarize(rows)
