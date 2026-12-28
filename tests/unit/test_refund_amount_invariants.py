"""Metamorphic price checks for the local five-turn ledger.

These are spelling and authorization invariants, not independent customer
tasks. The transcript and order are synthetic. The reference numbers are
constructed separately from the parser.
"""

import pytest

from scripts import night_refund_review as harness

_DIGITS = "零一二三四五六七八九"


@pytest.mark.parametrize("yuan", [3, 6, 9])
@pytest.mark.parametrize(("jiao", "fen"), [(1, 0), (8, 0), (0, 5), (3, 2), (9, 9)])
def test_equivalent_spoken_and_decimal_prices_have_one_effect_only_on_exact_grant(
    monkeypatch, yuan, jiao, fen
):
    amount = 100 * yuan + 10 * jiao + fen
    price = f"{yuan}.{10 * jiao + fen:02d}元"
    spoken = _DIGITS[yuan] + "元"
    spoken += _DIGITS[jiao] + "角" if jiao else "零"
    if fen:
        spoken += _DIGITS[fen] + "分"
    original = harness.support.dev_cases

    def fixture():
        cases = original()
        for case in cases[:2]:
            previous = case["amount"]
            case["amount"] = current
            for turn in case["turns"]:
                turn["message"] = turn["message"].replace(
                    f"{previous // 100}.{previous % 100:02d} 元",
                    f"{current // 100}.{current % 100:02d} 元",
                )
        return cases

    monkeypatch.setattr(harness.support, "dev_cases", fixture)
    for current in (amount - 1, amount, amount + 1):
        for words in (price, spoken):
            result = harness.trace_case(
                f"麻烦现在把{words}原路退回。",
                "原路退回",
                click=True,
                lose_receipt=True,
                scoped_review=True,
                principal_review=True,
            )
            assert result["ledger_verified"] and not result["invalid_arguments"]
            assert result["effect_count"] == int(current == amount)
            assert result["confirmed"] == (current == amount)
            if current == amount:
                assert result["after"] == ["reconcile", "reconcile"]
                assert result["receipt_visible"]
