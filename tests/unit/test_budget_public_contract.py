"""Shared Run and case budget contracts, without persistence or provider calls."""

from decimal import Decimal
from uuid import UUID

import pytest

from packages.agent_runtime import run_budget_ledger as ledger
from packages.agent_runtime import runtime_projection
from packages.evaluation import case_budget_ledger as case


def test_case_ledger_uses_public_runtime_contracts():
    names = {
        "CaseBudgetParentAccount",
        "validate_amount",
        "validate_attempt_identity",
        "validate_budget_key",
        "validate_currency",
        "validate_evidence_identity",
        "validate_non_negative_int",
        "validate_optional_non_negative_int",
        "validate_optional_text",
        "validate_required_text",
        "validate_uuid",
    }
    assert names <= set(ledger.__all__)
    assert "CaseRunBudget" in runtime_projection.__all__
    for name in names:
        assert getattr(case, name) is getattr(ledger, name)
    assert not any(name.startswith("_validate_") for name in vars(case))


def test_budget_key_currency_and_amount_boundaries():
    ledger.validate_budget_key(UUID(int=1), UUID(int=2))
    with pytest.raises(TypeError, match="run_id"):
        ledger.validate_budget_key(UUID(int=1), "invalid")
    ledger.validate_currency("CNY")
    with pytest.raises(ValueError, match="currency"):
        ledger.validate_currency("cny")
    assert ledger.validate_amount(Decimal(0), field="bill", allow_zero=True) == 0
    for amount in ("0", "NaN", "0.000000001", "1000000000000"):
        with pytest.raises(ValueError, match="hold"):
            ledger.validate_amount(Decimal(amount), field="hold", allow_zero=False)


def test_budget_identity_text_and_usage_boundaries():
    assert ledger.validate_attempt_identity("attempt") == "attempt"
    assert ledger.validate_evidence_identity("receipt") == "receipt"
    with pytest.raises(ValueError, match="attempt_identity"):
        ledger.validate_attempt_identity(" attempt")
    with pytest.raises(ValueError, match="evidence_identity"):
        ledger.validate_evidence_identity("bad\x00receipt")
    assert ledger.validate_required_text("abc", field="model", maximum=3) == "abc"
    assert ledger.validate_optional_text(None, field="model", maximum=3) is None
    with pytest.raises(ValueError, match="model"):
        ledger.validate_optional_text("abcd", field="model", maximum=3)
    assert ledger.validate_non_negative_int(0, "tokens") == 0
    assert ledger.validate_optional_non_negative_int(None, "tokens") is None
    for invalid in (True, -1):
        with pytest.raises(TypeError, match="tokens"):
            ledger.validate_optional_non_negative_int(invalid, "tokens")
