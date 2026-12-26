"""Anonymous synthetic ledger fixtures only."""

import json
from decimal import Decimal, localcontext

import pytest

from scripts.ctx47_fidelity import reconcile


def entry(key, cost=0.1):
    return dict(request_hash=key, input_tokens=12, output_tokens=3, cost_cny=cost)


def local(key, route="local"):
    return dict(entry(key, 0), route=route, input_tokens=0, output_tokens=0)


A = entry("private-A")
B = entry("private-B", 0.2)
C = local("private-C")
D = local("private-D", "conflict")


def test_exact_across_isolated_groups():
    report = reconcile(
        [[A], [C, dict(B, route="model"), D]],
        [[dict(A, cost_cny=Decimal("0.1000"))], [B]],
        reserved_cny=0.3,
    )
    assert report == {
        "groups": 2,
        "rows": 4,
        "paid": 2,
        "routes": {"model": 2, "local": 1, "conflict": 1},
        "input_tokens": 24,
        "output_tokens": 6,
        "cost_cny": "0.3",
        "reserved_cny": "0.3",
        "remaining_cny": "0",
    }
    assert "private" not in json.dumps(report)


def test_flat_unordered_and_local_only():
    assert reconcile([A, B], [B, A], reserved_cny=1)["remaining_cny"] == "0.7"
    assert reconcile([[C], [D]], [[], []], reserved_cny=0)["paid"] == 0
    free = entry("private-free", 0)
    assert reconcile([free], [free], reserved_cny=0)["paid"] == 1


def test_digits_survive_low_decimal_context():
    tiny = entry("private-tiny", Decimal("1e-31"))
    exact = "0.1" + "0" * 29 + "1"
    with localcontext() as context:
        context.prec = 2
        result = reconcile([A, tiny], [tiny, A], reserved_cny=Decimal(exact))
        assert result["cost_cny"] == exact
        with pytest.raises(ValueError):
            reconcile([A, tiny], [tiny, A], reserved_cny=0.1)


@pytest.mark.parametrize(
    "rows,paid",
    [
        ([], []),
        ([[]], [[]]),
        ([A], []),
        ([A], [A, A]),
        ([A, B], [A, A]),
        ([A], [B]),
        ([C], [C]),
        ([D], [entry("private-D")]),
        ([A, A], [A, A]),
        ([[A], [A]], [[A], [A]]),
        ([[C], [C]], [[], []]),
        ([[A], [local("private-A")]], [[A], []]),
        ([[A], [B]], [[B], [A]]),
        ([[A], [B]], [[A, B], []]),
        ([[A], [B]], [[A], [A]]),
        ([[A]], [[A], []]),
        ([A], [[A]]),
        ([A, [B]], [A, B]),
        ([dict(A, route=None)], [A]),
        ([dict(A, route="unknown")], [A]),
        ([A], [dict(A, route="model")]),
        ([dict(A, text="private")], [A]),
        ([A], [dict(A, extra="private")]),
        ([A], [dict(A, cost_cny=Decimal("0.100000000000000001"))]),
        ([A, B], [dict(A, cost_cny=0.2), dict(B, cost_cny=0.1)]),
        ([A, B], [dict(A, input_tokens=11), dict(B, input_tokens=13)]),
        ([A], [dict(A, output_tokens=4)]),
    ],
)
def test_mismatch(rows, paid):
    with pytest.raises(ValueError) as error:
        reconcile(rows, paid, reserved_cny=1)
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("request_hash", ""),
        ("request_hash", " x"),
        ("request_hash", 1),
        ("input_tokens", 0),
        ("input_tokens", True),
        ("output_tokens", -1),
        ("output_tokens", 3.0),
        ("cost_cny", None),
        ("cost_cny", False),
        ("cost_cny", -0.1),
        ("cost_cny", float("nan")),
        ("cost_cny", float("inf")),
        ("cost_cny", Decimal("sNaN")),
        ("cost_cny", "0.1"),
    ],
)
def test_invalid_even_if_both_agree(field, value):
    bad = dict(A, **{field: value})
    with pytest.raises(ValueError):
        reconcile([bad], [bad], reserved_cny=1)
    missing = A.copy()
    del missing[field]
    with pytest.raises(ValueError):
        reconcile([A], [missing], reserved_cny=1)


@pytest.mark.parametrize("row", [C, D])
@pytest.mark.parametrize("field", ["input_tokens", "output_tokens", "cost_cny"])
def test_nonmodel_must_be_zero(row, field):
    with pytest.raises(ValueError):
        reconcile([dict(row, **{field: 1})], [], reserved_cny=1)


@pytest.mark.parametrize("limit", [None, True, -1, 0.29, float("inf"), Decimal("NaN")])
def test_reservation(limit):
    with pytest.raises(ValueError):
        reconcile([[A], [B]], [[A], [B]], reserved_cny=limit)
