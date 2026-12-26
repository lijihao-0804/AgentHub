"""Offline anonymous payment reconciliation. No storage or network access.

Supply either two flat lists or two parallel lists of lists. Each inner list is
one isolated group. An empty payment group is valid for a local-only group.
reserved_cny caps the entire batch. Amounts use the decimal spelling of numeric
inputs, without rounding or tolerance. Parse JSON with parse_float=Decimal to
preserve digits beyond binary float precision. Totals are exact decimal strings.
"""

from decimal import Decimal
from fractions import Fraction

_FIELDS = frozenset(("request_hash", "input_tokens", "output_tokens", "cost_cny"))
_ROUTES = ("model", "local", "conflict")


def _require(condition):
    if not condition:
        raise ValueError("Invalid anonymous ledger or reservation")


def _amount(value):
    _require(type(value) in (int, float, Decimal))
    number = Decimal(str(value)) if type(value) is float else Decimal(value)
    _require(number.is_finite() and number >= 0)
    return Fraction(number) if number else Fraction(0)


def _decimal_text(amount):
    # Fractions built from decimal inputs have terminating base-ten expansions.
    whole, remainder = divmod(amount.numerator, amount.denominator)
    if not remainder:
        return str(whole)
    digits = []
    while remainder:
        digit, remainder = divmod(10 * remainder, amount.denominator)
        digits.append(str(digit))
    return f"{whole}." + "".join(digits)


def _entry(row, *, payment):
    _require(type(row) is dict)
    _require(row.keys() == _FIELDS or (not payment and row.keys() == _FIELDS | {"route"}))
    key = row["request_hash"]
    _require(type(key) is str and key.isprintable() and key and not any(c.isspace() for c in key))
    route = row.get("route", "model")
    _require(type(route) is str and route in _ROUTES)
    incoming, outgoing = row["input_tokens"], row["output_tokens"]
    _require(type(incoming) is int and type(outgoing) is int)
    cost = _amount(row["cost_cny"])
    if route == "model":
        _require(incoming > 0 and outgoing > 0)
    else:
        _require(incoming == outgoing == cost == 0)
    return key, route, (incoming, outgoing, cost)


def reconcile(rows: list, paid: list, *, reserved_cny: int | float | Decimal) -> dict:
    """Require one exact same-group payment per model request and none otherwise.

    A recorded zero cost is distinct from an unknown cost. Missing records,
    duplicate identities, unsupported fields and over-budget batches fail closed.
    """
    limit = _amount(reserved_cny)
    _require(type(rows) is list and rows and type(paid) is list)
    if type(rows[0]) is dict:
        rows, paid = [rows], [paid]
    _require(len(rows) == len(paid))
    seen = set()
    counts = dict.fromkeys(_ROUTES, 0)
    incoming = outgoing = 0
    spent = Fraction(0)
    for group, payments in zip(rows, paid, strict=True):
        _require(type(group) is list and group and type(payments) is list)
        expected = {}
        for row in group:
            key, route, usage = _entry(row, payment=False)
            _require(key not in seen)
            seen.add(key)
            counts[route] += 1
            if route == "model":
                expected[key] = usage
        for payment in payments:
            key, _, usage = _entry(payment, payment=True)
            _require(expected.pop(key, None) == usage)
            incoming += usage[0]
            outgoing += usage[1]
            spent += usage[2]
            _require(spent <= limit)
        _require(not expected)
    return {
        "groups": len(rows),
        "rows": len(seen),
        "routes": counts,
        "paid": counts["model"],
        "input_tokens": incoming,
        "output_tokens": outgoing,
        "cost_cny": _decimal_text(spent),
        "reserved_cny": _decimal_text(limit),
        "remaining_cny": _decimal_text(limit - spent),
    }
